import sys
try:
    from curl_cffi import requests as cffi_requests
    USE_CFFI = True
except ImportError:
    cffi_requests = None
    USE_CFFI = False
import requests
from bs4 import BeautifulSoup
import threading
import queue
import time
from urllib.parse import urljoin, urlparse, urlunparse
import gspread
from oauth2client.service_account import ServiceAccountCredentials
import pandas as pd
import os
import json

DEFAULT_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    'Accept-Language': 'vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7',
}


def http_get(url, timeout=15):
    if USE_CFFI:
        return cffi_requests.get(url, headers=DEFAULT_HEADERS, impersonate="chrome120", timeout=timeout, allow_redirects=True)
    return requests.get(url, headers=DEFAULT_HEADERS, timeout=timeout, allow_redirects=True)


def normalize_link_domain(url, active_domain):
    """Rewrite legacy vlxx.* URLs to the current live active_domain."""
    if not url or url == 'N/A':
        return url
    try:
        p = urlparse(url)
        target = urlparse(active_domain)
        if p.netloc and target.netloc and p.netloc.lower().startswith("vlxx.") and p.netloc.lower() != target.netloc.lower():
            return urlunparse(p._replace(scheme=target.scheme or 'https', netloc=target.netloc))
    except Exception:
        pass
    return url


def persist_domain(config, new_dom):
    if config.get('DOMAIN', '').rstrip('/').lower() == new_dom.rstrip('/').lower():
        return
    print(f"[INFO] Updating DOMAIN in config.json: {config.get('DOMAIN')} -> {new_dom}")
    config['DOMAIN'] = new_dom
    try:
        with open('config.json', 'w', encoding='utf-8') as f:
            json.dump(config, f, ensure_ascii=False, indent=2)
    except Exception as ex:
        print(f"[WARN] Could not persist updated DOMAIN to config.json: {ex}")

# Locks
sheets_lock = threading.Lock()

# Queues and flags
page_queue = queue.Queue()
detail_queue = queue.Queue()
stop_scraping = False
queueing_complete = False
all_video_data = []

# Load config from config.json
def load_config():
    try:
        with open('config.json', 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        print(f"Lỗi khi đọc config.json: {e}")
        return {}

# Load existing data from data.txt
def load_existing_data(config):
    if os.path.exists(config['DATA_TXT']):
        try:
            with open(config['DATA_TXT'], 'r', encoding='utf-8') as f:
                existing_data = json.load(f)
            return [v for v in existing_data if v.get('id') != 'N/A']
        except Exception:
            return []
    return []

# Scrape pagination page
def scrape_page(page_num, config, update_global=True, debug=False):
    global stop_scraping
    if stop_scraping and not debug:
        return []
    url = f"{config['DOMAIN'].rstrip('/')}/" if page_num == 1 else f"{config['DOMAIN'].rstrip('/')}/new/{page_num}/"
    try:
        response = http_get(url, timeout=15)
        if debug:
            print(f"[DEBUG] GET {url} (cffi={USE_CFFI}) -> HTTP {response.status_code} | final={response.url} | len={len(response.text)}")
        if response.status_code != 200:
            if debug:
                soup_err = BeautifulSoup(response.text, 'html.parser')
                t_err = soup_err.title.get_text(strip=True) if soup_err.title else "(no title)"
                print(f"[ERROR] Non-200 response on page {page_num}: HTTP {response.status_code} | title={t_err!r}")
            return []
    except Exception as e:
        if debug:
            print(f"[ERROR] Request failed on page {page_num} ({url}): {type(e).__name__}: {e}")
        return []
    soup = BeautifulSoup(response.text, 'html.parser')
    items = soup.find_all('div', class_='vcard') or soup.find_all('div', class_='video-item')
    if not items:
        if debug:
            t_txt = soup.title.get_text(strip=True) if soup.title else "(no title)"
            print(f"[ERROR] 0 'div.vcard'/'div.video-item' elements found on {response.url} | title={t_txt!r} | snippet={response.text[:250].replace(chr(10), ' ')!r}")
        if not debug:
            stop_scraping = True
        return []
    # Auto-detect domain redirect on page 1 if valid video items were found
    if page_num == 1 and response.url:
        p_orig = urlparse(config['DOMAIN'])
        p_final = urlparse(str(response.url))
        if p_final.scheme and p_final.netloc and p_final.netloc.lower() != p_orig.netloc.lower():
            new_dom = f"{p_final.scheme}://{p_final.netloc}"
            print(f"[INFO] Domain redirect detected: {config['DOMAIN']} -> {new_dom}")
            persist_domain(config, new_dom)
    video_data = []
    for item in items:
        video_id = item.get('id', '').replace('video-', '') if item.get('id') else 'N/A'
        if video_id == 'N/A':
            continue
        a_tag = item.find('a')
        title = a_tag.get('title', 'N/A') if a_tag else 'N/A'
        link = urljoin(config['DOMAIN'], a_tag.get('href', 'N/A')) if a_tag else 'N/A'
       
        img_tag = item.find('img', class_='video-image') or item.find('img')
        thumbnail = img_tag.get('data-original', img_tag.get('src', 'N/A')) if img_tag else 'N/A'
        thumbnail = urljoin(config['DOMAIN'], thumbnail) if thumbnail != 'N/A' and not thumbnail.startswith('http') else thumbnail
       
        ribbon_div = item.find('span', class_='vcard-badge') or item.find('div', class_='ribbon')
        ribbon = ribbon_div.text.strip() if ribbon_div else 'N/A'
       
        data = {
            'page': page_num,
            'id': str(video_id),  # Ensure ID is string
            'title': title,
            'link': link,
            'thumbnail': thumbnail,
            'ribbon': ribbon
        }
        video_data.append(data)
        if update_global:
            with sheets_lock:
                existing_index = next((i for i, v in enumerate(all_video_data) if v['id'] == str(video_id)), None)
                if existing_index is not None:
                    all_video_data[existing_index].update(data)
                else:
                    all_video_data.append(data)
    return video_data

# Check if page 1 has new videos by comparing video IDs (with automatic fallback domain discovery)
def has_new_videos_page1(config):
    existing_ids = {str(v['id']) for v in all_video_data if v['id'] != 'N/A'}  # Ensure string
    print(f"Existing IDs count: {len(existing_ids)}")
    temp_video_data = scrape_page(1, config, update_global=False, debug=True)  # Don't modify global data

    # If primary DOMAIN failed (expired/SSL mismatch/no redirect), probe FALLBACK_DOMAINS automatically
    if not temp_video_data:
        candidates = []
        for d in config.get('FALLBACK_DOMAINS', []):
            d_clean = d.rstrip('/')
            if d_clean.lower() != config.get('DOMAIN', '').rstrip('/').lower() and d_clean not in candidates:
                candidates.append(d_clean)
        for cand in candidates:
            print(f"[INFO] Probing fallback domain: {cand} ...")
            old_dom = config['DOMAIN']
            config['DOMAIN'] = cand
            cand_data = scrape_page(1, config, update_global=False, debug=True)
            if cand_data:
                print(f"[OK] Found live working domain: {config['DOMAIN']} ({len(cand_data)} items on page 1)")
                persist_domain(config, config['DOMAIN'])
                temp_video_data = cand_data
                break
            config['DOMAIN'] = old_dom

    new_ids = {str(v['id']) for v in temp_video_data if v['id'] != 'N/A'}  # Ensure string
    print(f"IDs found on page 1 ({len(new_ids)}): {sorted(new_ids, reverse=True)[:10]}")
    if not new_ids:
        raise RuntimeError(f"Trang 1 ({config.get('DOMAIN')}) và toàn bộ FALLBACK_DOMAINS không trả về video nào!")
    new_videos = new_ids - existing_ids
    print(f"New video IDs detected ({len(new_videos)}): {sorted(new_videos, reverse=True)}")
    return bool(new_videos)

# Worker for pagination
def worker(config):
    while not stop_scraping:
        try:
            page_num = page_queue.get_nowait()
        except queue.Empty:
            break
       
        scrape_page(page_num, config)
        page_queue.task_done()
        time.sleep(0.5)

# Convert views to number
def convert_views(views_str):
    try:
        views_str = views_str.lower().replace(',', '')
        if 'k' in views_str:
            return int(float(views_str.replace('k', '')) * 1000)
        elif 'm' in views_str:
            return int(float(views_str.replace('m', '')) * 1000000)
        return int(views_str)
    except (ValueError, AttributeError):
        return 0

# Convert likes/dislikes to number
def convert_likes_dislikes(value):
    try:
        return int(value.replace('.', ''))
    except (ValueError, AttributeError):
        return 0

# Convert rating to number
def convert_rating(rating_str):
    try:
        return int(rating_str.replace('%', ''))
    except (ValueError, AttributeError):
        return 0

# Scrape detail page
def scrape_detail(detail_link, active_domain=None):
    if active_domain:
        detail_link = normalize_link_domain(detail_link, active_domain)
    try:
        response = http_get(detail_link, timeout=15)
        if response.status_code != 200:
            return None
    except Exception:
        return None
    soup = BeautifulSoup(response.text, 'html.parser')
    video_div = soup.find('div', id='video')
    if not video_div:
        return None
    detail_data = {}
    detail_data['video_id'] = str(video_div.get('data-id', 'N/A'))  # Ensure string
    if detail_data['video_id'] == 'N/A':
        return None
    stats_div = soup.find('div', class_='video-stats')
    if stats_div:
        detail_data['likes'] = convert_likes_dislikes(stats_div.find('span', class_='likes').text.strip() if stats_div.find('span', class_='likes') else '0')
        detail_data['dislikes'] = convert_likes_dislikes(stats_div.find('span', class_='dislikes').text.strip() if stats_div.find('span', class_='dislikes') else '0')
        detail_data['rating'] = convert_rating(stats_div.find('span', class_='rating').text.strip() if stats_div.find('span', class_='rating') else '0')
        detail_data['views'] = convert_views(stats_div.find('span', class_='views').text.strip() if stats_div.find('span', class_='views') else '0')
    info_div = soup.find('div', class_='video-info')
    if info_div:
        detail_data['video_code'] = info_div.find('span', class_='video-code').text.strip() if info_div.find('span', class_='video-code') else 'N/A'
        detail_data['video_link'] = info_div.find('span', class_='video-link').text.strip() if info_div.find('span', class_='video-link') else 'N/A'
    desc_div = soup.find('div', class_='video-description')
    detail_data['description'] = desc_div.text.strip()[:1000] + '...' if desc_div and len(desc_div.text.strip()) > 1000 else (desc_div.text.strip() if desc_div else 'N/A')
    actress_div = soup.find('div', class_='actress-tag')
    detail_data['actress'] = actress_div.find('a').get('title', 'N/A') if actress_div and actress_div.find('a') else 'N/A'
    return detail_data

# Worker for details
def detail_worker(config):
    while not (queueing_complete and detail_queue.empty()):
        try:
            detail_link = detail_queue.get(timeout=5)
            if detail_link is None:
                detail_queue.task_done()
                break
            detail_data = scrape_detail(detail_link, config.get('DOMAIN'))
            if detail_data:
                print(f"Scraped: {detail_link}")
                with sheets_lock:
                    for video in all_video_data:
                        if video['id'] == detail_data['video_id']:
                            video.update(detail_data)  # Overwrite stats data
                            break
           
            detail_queue.task_done()
            time.sleep(config['DETAIL_DELAY'])
        except queue.Empty:
            if queueing_complete:
                break
        except Exception:
            detail_queue.task_done()

# Save data.txt as JSON, sorted by page (asc) and id (desc)
def save_data_txt(config):
    try:
        df = pd.DataFrame(all_video_data)
        df['id'] = pd.to_numeric(df['id'], errors='coerce')
        df = df.drop_duplicates(subset=['id'], keep='last')
        df = df.sort_values(by=['page', 'id'], ascending=[True, False])
        sorted_data = df.to_dict('records')
        with open(config['DATA_TXT'], 'w', encoding='utf-8') as f:
            json.dump(sorted_data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[ERROR] save_data_txt failed: {e}")

# Update Google Sheets
def update_google_sheets(config):
    if not os.path.exists(config['CREDENTIALS_FILE']):
        return
    try:
        creds = ServiceAccountCredentials.from_json_keyfile_name(config['CREDENTIALS_FILE'], config['SCOPE'])
        client = gspread.authorize(creds)
        sheet = client.open_by_key(config['SHEET_ID']).sheet1
       
        if all_video_data:
            df = pd.DataFrame(all_video_data)
            df['id'] = pd.to_numeric(df['id'], errors='coerce')
            df = df.drop_duplicates(subset=['id'], keep='last')
            df = df.sort_values(by=['page', 'id'], ascending=[True, False])
            values = [df.columns.values.tolist()] + df.values.tolist()
           
            df.to_csv(config['TEMP_CSV'], index=False, encoding='utf-8')
            with sheets_lock:
                sheet.clear()
                sheet.update(values=values, range_name='A1')
            print(f"[OK] Updated Google Sheet ({len(df)} rows).")
    except Exception as e:
        print(f"[ERROR] update_google_sheets failed: {e}")

# Main function
def main():
    global stop_scraping, queueing_complete
    start_total = time.time()
    steps = []
    # Load config
    config = load_config()
    if not config:
        print("Không thể đọc config.json, thoát!")
        return
    # Step 1: Load existing data from data.txt
    all_video_data.extend(load_existing_data(config))
    print(f"Đã load {len(all_video_data)} video từ data.txt")
    steps.append(f"Đã đọc file data.txt, load {len(all_video_data)} video.")
    # Step 2: Check page 1 for new videos
    has_new = has_new_videos_page1(config)
    if has_new:
        print("Có video mới trên trang 1.")
        steps.append("Quét trang 1, có video mới.")
        max_pages = config['MAX_PAGES']
        steps.append(f"Quét pagination từ trang 1 đến {config['MAX_PAGES']}.")
    else:
        print("Không có video mới trên trang 1.")
        steps.append("Quét trang 1, không có video mới.")
        max_pages = 3  # Scrape first 3 pages for details
        steps.append("Quét pagination trang 1 đến 3.")
    # Step 3: Scrape pagination
    for page_num in range(1, max_pages + 1):  # Start from 1 to ensure page 1 is updated
        page_queue.put(page_num)
    threads = []
    for _ in range(config['NUM_THREADS']):
        t = threading.Thread(target=worker, args=(config,))
        t.start()
        threads.append(t)
   
    for t in threads:
        t.join()
    # Step 4: Prepare pending details
    if has_new:
        pending_links = [normalize_link_domain(video['link'], config['DOMAIN']) for video in all_video_data if video.get('link', 'N/A') != 'N/A']
        steps.append("Quét details cho toàn bộ video.")
    else:
        pending_links = [normalize_link_domain(video['link'], config['DOMAIN']) for video in all_video_data if video.get('page', 0) <= 3 and video.get('link', 'N/A') != 'N/A']
        steps.append("Quét details cho video ở 3 trang đầu.")
    pending_links = list(set(pending_links))  # Remove duplicates
    print(f"Total detail links to scrape: {len(pending_links)}")
    # Step 5: Queue detail links
    for link in pending_links:
        detail_queue.put(link)
    queueing_complete = True
    # Step 6: Scrape details with multiple threads
    detail_threads_list = []
    for _ in range(min(config['DETAIL_THREADS'], len(pending_links))):
        t = threading.Thread(target=detail_worker, args=(config,))
        t.start()
        detail_threads_list.append(t)
   
    for t in detail_threads_list:
        t.join()
    while not detail_queue.empty():
        try:
            detail_queue.get_nowait()
            detail_queue.task_done()
        except queue.Empty:
            break
    # Summary
    total_pages = len(set(video['page'] for video in all_video_data if video['page'] != 'N/A'))
    total_videos = len(all_video_data)
    total_detailed = len([video for video in all_video_data if 'views' in video])
    elapsed_total = time.time() - start_total
    print("Tổng quát các bước thực hiện:")
    for step in steps:
        print("- " + step)
    print(f"Tổng kết: {total_pages} trang, {total_videos} video, {total_detailed} video chi tiết, {elapsed_total:.2f}s")
    if all_video_data:
        save_data_txt(config)
        update_google_sheets(config)

if __name__ == "__main__":
    main()
