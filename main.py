import logging
import os
import re
import asyncio
import uuid
from curl_cffi import requests
from urllib.parse import urlparse, unquote, urlunparse, quote
from concurrent.futures import ThreadPoolExecutor

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    ContextTypes,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
)
from bs4 import BeautifulSoup
from keep_alive import keep_alive

# --- Configuration ---
TOKEN = os.getenv("BOT_TOKEN", "8283957939:AAEuYfu5_V4e5skwJvHDK-mal35xmQ8Lc-w")

# Logging Configuration
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# --- Global Cache ---
url_cache = {}

# --- Helpers ---
class UrlUtils:
    @staticmethod
    def extract_base_url(url):
        parsed = urlparse(url)
        return f"{parsed.scheme}://{parsed.netloc}"

    @staticmethod
    def extract_title(url):
        parsed = urlparse(url)
        path = unquote(parsed.path)
        path_parts = path.strip('/').split('-')
        title = ' '.join(path_parts).replace('.html', '').title()
        
        # Arabic title cleanup logic
        if title.startswith("مسلسل"):
            words = title.split()
            clean_title = []
            for word in words:
                clean_title.append(word)
                if any(char.isdigit() for char in word):
                    break
            title = ' '.join(clean_title)
        return title

    @staticmethod
    def find_last_numeric_segment(path_unquoted):
        parts = path_unquoted.strip('/').split('-')
        for i in range(len(parts) - 1, -1, -1):
            if re.fullmatch(r'\d+', parts[i]):
                return i, parts[i]
        return None, None

    @staticmethod
    def build_next_episode_url(base_url, episode_number):
        p = urlparse(base_url)
        path_unquoted = unquote(p.path)
        idx, _ = UrlUtils.find_last_numeric_segment(path_unquoted)
        
        if idx is None:
            return None
            
        parts = path_unquoted.strip('/').split('-')[:idx+1]
        parts[-1] = str(episode_number)
        new_path = '/' + '-'.join(parts)
        
        quoted_path = quote(new_path, safe="/%")
        new_parsed = (p.scheme, p.netloc, quoted_path, '', '', '')
        return urlunparse(new_parsed)

    @staticmethod
    def extract_episode_number(url):
        p = urlparse(url)
        path_unquoted = unquote(p.path)
        _, num = UrlUtils.find_last_numeric_segment(path_unquoted)
        return int(num) if num else None

    @staticmethod
    def get_quality_rank(quality_str):
        """Helper to sort qualities descending (higher number = better)."""
        match = re.search(r'(\d+)', quality_str)
        if match:
            return int(match.group(1))
        return 0

# --- Scraper Logic ---
class ArabSeedScraper:
    TIMEOUT = 30

    def __init__(self):
        # Use curl_cffi Session to impersonate Chrome browser TLS fingerprint
        self.session = requests.Session(impersonate="chrome")

    def follow_redirect(self, url):
        try:
            # curl_cffi handles redirects automatically by default, but we control it for custom logic if needed
            r = self.session.get(url, allow_redirects=False, timeout=self.TIMEOUT)
            if 'location' in r.headers:
                return r.headers['location']
            r2 = self.session.get(url, allow_redirects=True, timeout=self.TIMEOUT)
            return r2.url
        except Exception as e:
            logger.error(f"Error following redirect: {e}")
            return None

    def _extract_r_link(self, redirected_url):
        if '?r=' in redirected_url:
            return redirected_url
        try:
            tmp = self.session.get(redirected_url, timeout=self.TIMEOUT)
            m = re.search(r'(https?://[^"\'>\s]+/category/downloadz/\?r=\d+[^"\'>\s]*)', tmp.text)
            if m: return m.group(1)
            if '?r=' in tmp.url: return tmp.url
            if 'location' in tmp.headers and '?r=' in tmp.headers['location']:
                return tmp.headers['location']
        except Exception:
            pass
        return None

    def _extract_final_asd_url(self, r_link, r_soup, r_page_text):
        btn_tag = (r_soup.find('a', id='btn') or 
                   r_soup.select_one('a.downloadbtn') or 
                   r_soup.find('a', class_='downloadbtn'))
        if btn_tag and btn_tag.get('href'):
            candidate = btn_tag.get('href')
            if candidate.startswith('/'):
                candidate = UrlUtils.extract_base_url(r_link) + candidate
            return candidate

        dynamic_param_pattern = r'([?&][a-zA-Z0-9_]+\d*=[^"&\']+)'
        qs_matches = re.findall(dynamic_param_pattern, r_page_text)
        params = []
        for q in qs_matches:
            normalized_param = q.lstrip('?&')
            if normalized_param.lower().startswith('r='): continue
            param_name = normalized_param.split('=', 1)[0]
            if not any(p.startswith(param_name + '=') for p in params):
                params.append(normalized_param)
        
        if params:
            sep = '&' if '?' in r_link else '?'
            return r_link + sep + '&'.join(params)
        return r_link

    def _extract_file_details(self, soup, file_link):
        file_name = None
        file_size = None
        try:
            name_span = soup.select_one('.TitleCenteral h3 span')
            if name_span: file_name = name_span.get_text(strip=True)
            size_span = soup.select_one('.TitleCenteral h3:nth-of-type(2) span')
            if size_span: file_size = size_span.get_text(strip=True)
        except Exception: pass

        if not file_size:
            h3 = soup.find('h3')
            if h3:
                msize = re.search(r'الحجم[:\s\-–]*([\d\.,]+\s*(?:MB|GB))', h3.get_text())
                if msize: file_size = msize.group(1)

        if not file_name:
            file_name = os.path.basename(file_link) if file_link else "unknown"
        return file_name, file_size

    def get_download_info(self, server_href, referer):
        if referer: self.session.headers.update({"Referer": referer})
        try:
            redirected = self.follow_redirect(server_href)
            if not redirected: return None
            
            r_link = self._extract_r_link(redirected)
            if not r_link: return None
            
            r_page = self.session.get(r_link, timeout=self.TIMEOUT)
            r_soup = BeautifulSoup(r_page.text, 'html.parser')
            final_asd_url = self._extract_final_asd_url(r_link, r_soup, r_page.text)
            
            final_resp = self.session.get(final_asd_url, timeout=15)
            f_soup = BeautifulSoup(final_resp.text, 'html.parser')
            
            final_tag = (f_soup.find('a', id='btn') or 
                         f_soup.find('a', class_='downloadbtn') or 
                         f_soup.find('a', href=re.compile(r'\.mp4')))
            if not final_tag: return None
            
            file_link = final_tag.get('href')
            if file_link and file_link.startswith('/'):
                file_link = UrlUtils.extract_base_url(final_asd_url) + file_link
                
            file_name, file_size = self._extract_file_details(f_soup, file_link)
            
            return {
                'direct_link': file_link.replace(" ", ".") if file_link else None,
                'file_name': file_name,
                'file_size': file_size or "Unknown"
            }
        except Exception as e:
            logger.error(f"Error in download info: {e}")
            return None

    async def scrape_episode_async(self, url, status_message_func):
        """
        Asynchronous scraping logic with real-time status updates.
        status_message_func: async function(qualities_status_dict) -> None
        """
        try:
            if '/l/' in url or 'reviewrate.net' in url:
                url = self.follow_redirect(url) or url

            try:
                resp = self.session.get(url, timeout=self.TIMEOUT)
            except Exception:
                return 2, "Connection Error"

            if resp.status_code == 404: return 1, "Page Not Found (404)"
            if resp.status_code != 200: return 2, f"Server returned status {resp.status_code}"

            if any(p in resp.text.lower() for p in ['لم يتم العثور', 'page not found', 'صفحة غير موجودة', 'not found']):
                return 1, "Content not found on page."

            soup = BeautifulSoup(resp.text, 'html.parser')
            download_anchor = (soup.find('a', href=re.compile(r'/download/')) or 
                               soup.find('a', class_=re.compile(r'download__btn|downloadBTn')))
                               
            if not download_anchor: return 1, "No download page link found."

            quality_page_url = download_anchor.get('href')
            if quality_page_url.startswith('/'):
                quality_page_url = UrlUtils.extract_base_url(url) + quality_page_url
            
            base_url = UrlUtils.extract_base_url(url)
            q_resp = self.session.get(quality_page_url, headers={'Referer': base_url + '/'}, timeout=self.TIMEOUT)
            q_soup = BeautifulSoup(q_resp.text, 'html.parser')
            
            server_links = q_soup.find_all('a', href=re.compile(r'/l/'))
            if not server_links:
                server_links = (q_soup.select('ul.downloads__links__list a') or 
                                q_soup.find_all('a', class_=re.compile(r'download__item|arabseed')))

            if not server_links: return 1, "No server links found on quality page."

            # --- Extract Initial Qualities for UI ---
            found_qualities = [] # List of tuples (quality, href_object)
            
            for a in server_links:
                href = a.get('href')
                if not href: continue
                if 'arabseed' not in href and 'عرب سيد' not in a.get_text(" ", strip=True):
                    continue

                quality = "Unknown"
                parent_with_quality = a.find_parent(attrs={"data-quality": True})
                if parent_with_quality:
                    quality = parent_with_quality.get('data-quality')
                else:
                    text_content = a.get_text(" ", strip=True)
                    q_match = re.search(r'(\d{3,4}p)', text_content)
                    if q_match:
                        quality = q_match.group(1)
                    else:
                        prev_text = a.find_previous('div', class_=re.compile(r'txt|text'))
                        if prev_text:
                            q_match = re.search(r'(\d{3,4}p)', prev_text.get_text())
                            if q_match: quality = q_match.group(1)
                
                # Deduplicate based on quality name (keep first found)
                if not any(q[0] == quality for q in found_qualities):
                    found_qualities.append((quality, a))

            # Sort qualities for display
            found_qualities.sort(key=lambda x: UrlUtils.get_quality_rank(x[0]), reverse=True)

            # Initialize Status Dictionary: {quality: '🔎'}
            status_dict = {q[0]: '🔎' for q in found_qualities}
            
            # Send Initial Status (Found Qualities)
            await status_message_func(status_dict)

            results = []
            referer = UrlUtils.extract_base_url(quality_page_url) + "/"

            # Process Each Quality
            for quality, a_tag in found_qualities:
                href = a_tag.get('href')
                
                # Update Status: Processing
                status_dict[quality] = '⏳'
                await status_message_func(status_dict)
                
                # Run blocking download info in thread
                loop = asyncio.get_running_loop()
                info = await loop.run_in_executor(executor, self.get_download_info, href, referer)
                
                if info and info.get('direct_link'):
                    results.append({
                        'quality': quality,
                        'size': info.get('file_size', '?'),
                        'link': info['direct_link']
                    })
                    # Update Status: Success
                    status_dict[quality] = '✅'
                else:
                    # Update Status: Fail
                    status_dict[quality] = '❌'
                
                await status_message_func(status_dict)
                await asyncio.sleep(0.3) 

            if not results: return 1, "Failed to extract valid download links."
            
            title = UrlUtils.extract_title(url)
            return 0, {'title': title, 'links': results}

        except Exception as e:
            logger.error(f"Scrape exception: {e}")
            return 2, f"Unexpected error: {str(e)}"

# --- Bot Logic ---
executor = ThreadPoolExecutor(max_workers=4)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 اهلا بك في بوت التحميل من عرب سيد!\n\n"
        "🎬 ارسل رابط الحلقة او الفيلم مباشرة وسأقوم بجلب روابط التحميل لك.\n"
        "🚀 يدعم البوت التحميل التلقائي للحلقات التالية."
    )

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = update.message.text.strip()
    if not url.startswith('http'):
        await update.message.reply_text("❌ الرابط غير صالح، يرجى ارسال رابط صحيح.")
        return

    await process_url(update, context, url)

async def process_url(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str, is_auto=False):
    # Determine target (Chat or Message)
    target_message = update.message or update.callback_query.message
    
    # Extract title for headers
    media_title = UrlUtils.extract_title(url)
    
    # 1. Send Initial Status Message
    status_msg = None
    if not is_auto:
        initial_text = "⏳ جاري المعالجة، يرجى الانتظار..."
        status_msg = await target_message.reply_text(initial_text)
    else:
        # Auto Mode: "Robot" style status
        initial_text = (
            f"⌯ {media_title}\n"
            f"ـ━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🚀 جاري جلب الحلقة تلقائياً..."
        )
        status_msg = await target_message.reply_text(initial_text)

    scraper = ArabSeedScraper()
    
    # Helper to update status UI live
    async def update_status_ui(status_dict):
        # Format:
        # ⌯ {media_title}
        # ـ━━━━━━━━━━━━━━━━━━━━━━
        # 📁 جاري استخراج روابط التحميل
        # ـ━━━━━━━━━━━━━━━━━━━━━━
        # {Qualities List}
        
        lines = [
            f"⌯ {media_title}",
            "ـ━━━━━━━━━━━━━━━━━━━━━━",
            "📁 جاري استخراج روابط التحميل", 
            "ـ━━━━━━━━━━━━━━━━━━━━━━"
        ]
        for q, icon in status_dict.items():
            lines.append(f"{icon} الجودة {q}")
        
        new_text = "\n".join(lines)
             
        try:
            # Only edit if text is different
            if status_msg.text != new_text:
                await status_msg.edit_text(new_text)
        except Exception:
            pass 

    # 2. Start Scraping
    code, result = await scraper.scrape_episode_async(url, update_status_ui)
    
    # 3. Handle Result
    if code == 0:
        # Success
        data = result
        title = data['title']
        links = data['links']
        
        # Sort links: Highest quality first
        links.sort(key=lambda x: UrlUtils.get_quality_rank(x['quality']), reverse=True)
        
        keyboard = []
        for link in links:
            # Format: [ 2617.89 ميجا بايت ] • 1080
            btn_text = f"[ {link['size']} ] • {link['quality']}"
            keyboard.append([InlineKeyboardButton(btn_text, url=link['link'])])
        
        # Add Navigation Buttons if Episode
        ep_num = UrlUtils.extract_episode_number(url)
        if ep_num is not None:
            next_ep_num = ep_num + 1
            next_url = UrlUtils.build_next_episode_url(url, next_ep_num)
            
            nav_row = []
            if next_url:
                short_id = str(uuid.uuid4())[:8]
                url_cache[short_id] = next_url
                
                # Single Next Button
                nav_row.append(InlineKeyboardButton(f"الحلقة {next_ep_num} ⏭️", callback_data=f"next|{short_id}"))
                # Auto Fetch Button
                nav_row.append(InlineKeyboardButton(f"جلب الكل تلقائياً 🔄", callback_data=f"auto|{short_id}"))

            if nav_row:
                keyboard.append(nav_row)

        reply_markup = InlineKeyboardMarkup(keyboard)
        
        # Final Message Format
        msg_text = (
            f"⭕ تــحـــمــيـــل عـــــــرب ســـيـــــد مـبــــاشـــــر 🗂\n"
            f"ـ━━━━━━━━━━━━━━━━━━━━━━\n"
            f"⌯ {title}\n\n"
            f"📁 اختر جودة التحميل:"
        )
        
        # Delete status message then send result
        await status_msg.delete()
        await target_message.reply_text(msg_text, reply_markup=reply_markup)
        
        return "SUCCESS"
        
    elif code == 1:
        # Not Found
        if is_auto:
            # In auto mode, we don't show "Error 404", we assume end of series
            await status_msg.delete()
            return "NOT_FOUND_AUTO"
        else:
            await status_msg.edit_text(f"⚠️ لم يتم العثور على روابط. تأكد من الرابط او حاول مرة أخرى.\nالسبب: {result}")
            return "ERROR"
    else:
        # Other Errors
        await status_msg.edit_text(f"❌ حدث خطأ اثناء المعالجة.\nالخطأ: {result}")
        return "ERROR"

async def delete_after(message, delay):
    await asyncio.sleep(delay)
    try:
        await message.delete()
    except Exception:
        pass

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    
    data = query.data
    
    if data.startswith("next|"):
        short_id = data.split("|", 1)[1]
        next_url = url_cache.get(short_id)
        if next_url:
            # Standard single fetch
            await process_url(update, context, next_url)
        else:
            await query.message.reply_text("⚠️ الرابط منتهي الصلاحية.")

    elif data.startswith("auto|"):
        short_id = data.split("|", 1)[1]
        start_url = url_cache.get(short_id)
        
        if not start_url:
            await query.message.reply_text("⚠️ الرابط منتهي الصلاحية.")
            return

        # Notification for starting auto-fetch
        temp_msg = await query.message.reply_text(f"🚀 تم تفعيل الجلب التلقائي للحلقات القادمة...")
        asyncio.create_task(delete_after(temp_msg, 4))
        
        # Loop for auto-fetch
        current_url = start_url
        while True:
            # Call process_url with is_auto=True
            result_signal = await process_url(update, context, current_url, is_auto=True)
            
            if result_signal == "NOT_FOUND_AUTO":
                # Special case for 404 in auto mode
                await query.message.reply_text("✅ تم ارسال جميع الحلقات المتاحة حتي الان")
                break
            
            if result_signal == "ERROR":
                # Regular error
                err_msg = await query.message.reply_text("🛑 توقف الجلب التلقائي بسبب خطأ.")
                asyncio.create_task(delete_after(err_msg, 10))
                break
            
            # Prepare next URL
            ep_num = UrlUtils.extract_episode_number(current_url)
            if ep_num is None: break
            
            next_num = ep_num + 1
            next_url = UrlUtils.build_next_episode_url(current_url, next_num)
            
            if not next_url: break
            
            current_url = next_url
            # Small delay to prevent flood
            await asyncio.sleep(1.0)

def main():
    if not TOKEN:
        print("Error: BOT_TOKEN is not set.")
        return

    application = ApplicationBuilder().token(TOKEN).build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    application.add_handler(CallbackQueryHandler(handle_callback))

    print("Bot is running...")
    application.run_polling()

if __name__ == "__main__":
    keep_alive()
    main()
