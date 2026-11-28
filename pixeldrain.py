# pixeldrain uploader
# pip install requests requests-toolbelt tqdm colorama PySocks pymediainfo cryptography
import argparse
import base64
import sys
import os
import requests
import time
from tqdm import tqdm
from colorama import init, Fore, Style
from requests_toolbelt.multipart.encoder import MultipartEncoder, MultipartEncoderMonitor
from requests.auth import HTTPBasicAuth
from concurrent.futures import ThreadPoolExecutor, as_completed
from queue import Queue
import threading
import hashlib
import json
import re
import zlib

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pymediainfo import MediaInfo

init()

PIXELDRAIN_UPLOAD_URL = "https://pixeldrain.com/api/file"


def format_size(size_bytes):
    """Format a size in binary units (GiB/MiB/KiB/B) truncated to whole units."""
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    index = 0
    while index < len(units) - 1 and size_bytes >= 1024 ** (index + 1):
        index += 1
    return f"{size_bytes >> (10 * index)}{units[index]}"


MEDIAINFO_EXPIRES = ('5min', '10min', '1hour', '1day', '1week', '1month', '1year', 'never')
PRIVATEBIN_INSTANCES = ('https://enjoys.rocks/', 'https://p.bittenbyt.es/',
                        'https://privatebin.oxidizer.de/', 'https://pb.jaska.cc/')


def base58_encode(data):
    """Base58 (Bitcoin alphabet) encode the paste key for the URL fragment."""
    alphabet = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz'
    number = int.from_bytes(data, 'big')
    digits = ''
    while number:
        number, remainder = divmod(number, 58)
        digits = alphabet[remainder] + digits
    for byte in data:
        if byte:
            break
        digits = alphabet[0] + digits
    return digits


def compact_json(obj):
    """Compact JSON, byte-equivalent of the PrivateBin JS JSON.stringify."""
    return json.dumps(obj, separators=(',', ':')).encode()


def try_create_paste(server, text, expire, proxies):
    """Create a v2 paste on one instance; return its URL or None on any failure."""
    try:
        page = requests.get(server, timeout=20, proxies=proxies)
        select = re.search(r'id="pasteExpiration".*?</select>', page.text, re.S)
        options = re.findall(r'<option value="([^"]+)"', select.group(0)) if select else list(MEDIAINFO_EXPIRES)
        if expire not in options:
            expire = '1month' if '1month' in options else options[0]
        key = os.urandom(32)
        salt = os.urandom(8)
        derived = hashlib.pbkdf2_hmac('sha256', key, salt, 100000)
        iv = os.urandom(16)
        adata = [[base64.b64encode(iv).decode(), base64.b64encode(salt).decode(),
                  100000, 256, 128, 'aes', 'gcm', 'zlib'], 'plaintext', 0, 0]
        deflate = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        blob = deflate.compress(compact_json({'paste': text})) + deflate.flush()
        ciphertext = AESGCM(derived).encrypt(iv, blob, compact_json(adata))
        payload = {'v': 2, 'adata': adata,
                   'ct': base64.b64encode(ciphertext).decode(), 'meta': {'expire': expire}}
        response = requests.post(server, data=compact_json(payload), timeout=30,
                                 proxies=proxies, headers={'X-Requested-With': 'JSONHttpRequest'})
        result = response.json()
        if result.get('status') != 0:
            tqdm.write(f"{Fore.RED}[!] privatebin error on {server}: {result.get('message')}{Style.RESET_ALL}")
            return None
        return f"{server}?{result['id']}#{base58_encode(key)}"
    except (requests.RequestException, ValueError, KeyError) as e:
        tqdm.write(f"{Fore.YELLOW}[!] privatebin {server} unreachable: {e}{Style.RESET_ALL}")
        return None


def create_paste(text, expire, proxies):
    """Upload the paste to the first working PrivateBin instance; return the URL or None."""
    for server in PRIVATEBIN_INSTANCES:
        url = try_create_paste(server, text, expire, proxies)
        if url:
            return url
    return None


def attach_mediainfo(result, expire, proxies):
    """Upload the file's mediainfo report to PrivateBin and store the link in the result."""
    tqdm.write(f"{Fore.CYAN}[>] uploading mediainfo: {result['filename']}{Style.RESET_ALL}")
    try:
        report = MediaInfo.parse(result['path'], output='TEXT')
    except Exception as e:
        # unreadable file or missing mediainfo library: skip the mediainfo link for this file
        tqdm.write(f"{Fore.RED}[!] mediainfo error: {e}{Style.RESET_ALL}")
        return
    # strip local paths to avoid leaking folder names of the uploader
    report = report.replace(os.path.abspath(result['path']), os.path.basename(result['path']))
    report = report.replace(result['path'], os.path.basename(result['path']))
    report = re.sub(r'^Folder name\s*:.*\n?', '', report, flags=re.M)
    result['mediainfo'] = create_paste(report, expire, proxies)
    if result['mediainfo']:
        tqdm.write(f"{Fore.GREEN}[+] mediainfo: {result['mediainfo']}{Style.RESET_ALL}")
    else:
        tqdm.write(f"{Fore.RED}[!] mediainfo upload failed: {result['filename']}{Style.RESET_ALL}")


def format_entry(result, args):
    """Build the output line in the fixed order LINK - NAME - SIZE - MEDIAINFO."""
    entry = [result['link']]
    if args.out_name:
        entry.append(result['filename'])
    if args.out_size:
        entry.append(format_size(os.path.getsize(result['path'])))
    if args.out_mediainfo and result.get('mediainfo'):
        entry.append(result['mediainfo'])
    return ' - '.join(entry)


class PositionManager:
    """Manages tqdm positions for parallel uploads."""
    def __init__(self, max_positions):
        self.queue = Queue()
        for i in range(max_positions):
            self.queue.put(i)

    def acquire(self):
        return self.queue.get()

    def release(self, position):
        self.queue.put(position)


def upload_file_worker(file_path, file_index, total_files, api_key, position, is_parallel=False, proxies=None):
    """
    Upload worker with position-aware progress bar.
    Uses tqdm.write for all output to prevent breaking bars.
    """
    if not os.path.isfile(file_path):
        tqdm.write(f"{Fore.RED}[!] error: '{file_path}' missing file{Style.RESET_ALL}")
        return None

    file_handle = None

    try:
        file_size = os.path.getsize(file_path)
        if file_size == 0:
            tqdm.write(f"{Fore.RED}[!] error: empty file{Style.RESET_ALL}")
            return None

        tqdm.write(f"{Fore.BLUE}[>] [{file_index}/{total_files}] {os.path.basename(file_path)}{Style.RESET_ALL}")

        file_handle = open(file_path, 'rb')
        encoder = MultipartEncoder(
            fields={'file': (os.path.basename(file_path), file_handle, 'application/octet-stream')}
        )

        if is_parallel:
            desc_text = f"{Fore.YELLOW}[>] [{file_index}/{total_files}] uploading{Style.RESET_ALL}"
        else:
            desc_text = f"{Fore.YELLOW}[>] uploading{Style.RESET_ALL}"

        pbar = tqdm(
            total=file_size,
            unit='B',
            unit_scale=True,
            desc=desc_text,
            leave=False,
            position=position,
            file=sys.stdout,
            dynamic_ncols=True
        )

        def update_progress(monitor):
            pbar.update(monitor.bytes_read - pbar.n)

        progress_encoder = MultipartEncoderMonitor(encoder, update_progress)
        start_time = time.time()

        response = requests.post(
            PIXELDRAIN_UPLOAD_URL,
            auth=HTTPBasicAuth('', api_key),
            data=progress_encoder,
            headers={'Content-Type': encoder.content_type},
            timeout=300,
            proxies=proxies
        )

        pbar.close()
        elapsed_time = time.time() - start_time

        if response.status_code == 201:
            data = response.json()
            download_link = f"https://pixeldrain.com/u/{data['id']}"

            if is_parallel:
                tqdm.write(f"{Fore.GREEN}[+] [{file_index}/{total_files}] link: {download_link} ({elapsed_time:.1f}s){Style.RESET_ALL}")
            else:
                tqdm.write(f"{Fore.GREEN}[+] link: {download_link} ({elapsed_time:.1f}s){Style.RESET_ALL}")

            return {'link': download_link, 'filename': os.path.basename(file_path), 'path': file_path}
        else:
            tqdm.write(f"{Fore.RED}[!] error HTTP {response.status_code}: {response.text[:200]}{Style.RESET_ALL}")
            return None

    except Exception as e:
        tqdm.write(f"{Fore.RED}[!] error: {str(e)}{Style.RESET_ALL}")
        return None

    finally:
        if file_handle:
            file_handle.close()


def upload_with_retries_parallel(path, file_index, total_files, api_key, position, is_parallel=False, proxies=None):
    """Retry mechanism for parallel uploads."""
    max_attempts = 3

    for attempt in range(1, max_attempts + 1):
        result = upload_file_worker(path, file_index, total_files, api_key, position, is_parallel, proxies)
        if result is not None:
            return result

        if attempt < max_attempts:
            tqdm.write(f"{Fore.RED}[!] retry in 10s.. [{attempt}/{max_attempts - 1}]{Style.RESET_ALL}")
            time.sleep(10)

    return None


def parallel_upload(files, parallel, wait_time, api_key, proxies):
    """
    Execute parallel uploads with dynamic position management.
    Completed bars disappear (leave=False) and positions are recycled.
    """
    if not files:
        return []

    position_manager = PositionManager(parallel)
    results = []
    results_lock = threading.Lock()

    def worker(args):
        idx, file_path = args
        position = position_manager.acquire()
        try:
            result = upload_with_retries_parallel(file_path, idx, len(files), api_key, position, is_parallel=True, proxies=proxies)
            if result:
                with results_lock:
                    results.append(result)

            if wait_time > 0 and idx < len(files):
                time.sleep(wait_time)
            return result
        finally:
            position_manager.release(position)

    print(f"{Fore.CYAN}[>] starting {len(files)} uploads with {parallel} workers{Style.RESET_ALL}\n")

    with ThreadPoolExecutor(max_workers=parallel) as executor:
        futures = {executor.submit(worker, (i+1, f)): (i+1, f) for i, f in enumerate(files)}

        for future in as_completed(futures):
            try:
                future.result()
            except Exception as e:
                tqdm.write(f"{Fore.RED}[!] worker error: {e}{Style.RESET_ALL}")

    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Upload files or folders to Pixeldrain")
    parser.add_argument("path", help="Path to the file or folder to upload")
    parser.add_argument("--log", action="store_true", help="Save upload links to _links.txt files")
    parser.add_argument("--api-key", required=True, help="Pixeldrain API key")
    parser.add_argument(
        "--wait",
        type=int,
        default=0,
        help="Seconds to wait between uploads (default: 0)"
    )
    parser.add_argument(
        "--proxy",
        nargs='?',
        const='socks5://127.0.0.1:9050',
        default=None,
        help="Use proxy (default if empty: socks5://127.0.0.1:9050, or specify custom proxy URL)"
    )
    parser.add_argument(
        "--parallel",
        type=int,
        default=1,
        help="Number of parallel uploads (default: 1)"
    )
    parser.add_argument(
        "--out_name",
        action='store_true',
        help="Append the file name to the output links"
    )
    parser.add_argument(
        "--out_size",
        action='store_true',
        help="Append the file size to the output links"
    )
    parser.add_argument(
        "--out_mediainfo",
        nargs='?',
        const='1month',
        default=None,
        choices=MEDIAINFO_EXPIRES,
        metavar='EXPIRE',
        help=f"Append a PrivateBin mediainfo link to the output links (optional expire: {'|'.join(MEDIAINFO_EXPIRES)}, default: 1month)"
    )

    args = parser.parse_args()

    proxies = None
    if args.proxy is not None:
        proxies = {'http': args.proxy, 'https': args.proxy}
        print(f"{Fore.CYAN}[>] using proxy: {args.proxy}{Style.RESET_ALL}")

    upload_results = []
    total_files_count = 0

    # Single file mode
    if os.path.isfile(args.path):
        total_files_count = 1

        result = upload_with_retries_parallel(args.path, 1, 1, args.api_key, 0, is_parallel=False, proxies=proxies)
        if result:
            upload_results.append(result)
            if args.out_mediainfo:
                attach_mediainfo(result, args.out_mediainfo, proxies)

            if args.log:
                output_dir = os.path.dirname(args.path)
                filename = os.path.basename(args.path)
                log_path = os.path.join(
                    output_dir if output_dir else '.',
                    f"{os.path.splitext(filename)[0]}_links.txt"
                )
                try:
                    with open(log_path, 'w', encoding='utf-8') as log_file:
                        log_file.write(format_entry(result, args) + '\n')
                    print(f"{Fore.CYAN}[>] saved link to: {log_path}{Style.RESET_ALL}")
                except Exception as e:
                    print(f"{Fore.RED}[!] error saving link: {str(e)}{Style.RESET_ALL}")

    # Folder mode
    elif os.path.isdir(args.path):
        files = sorted([
            os.path.join(args.path, f)
            for f in os.listdir(args.path)
            if os.path.isfile(os.path.join(args.path, f))
        ], key=lambda x: os.path.basename(x).lower())
        total_files_count = len(files)

        if not files:
            print(f"{Fore.RED}[!] error: no files in folder{Style.RESET_ALL}")
            sys.exit(1)

        if args.parallel > 1:
            upload_results = parallel_upload(files, args.parallel, args.wait, args.api_key, proxies)
        else:
            for index, file_path in enumerate(files, 1):
                result = upload_with_retries_parallel(file_path, index, len(files), args.api_key, 0, is_parallel=False, proxies=proxies)
                if result:
                    upload_results.append(result)
                if index < len(files) and args.wait > 0:
                    tqdm.write(f"{Fore.YELLOW}[>] waiting {args.wait}s..{Style.RESET_ALL}")
                    time.sleep(args.wait)

        # Upload the mediainfo reports to PrivateBin
        if args.out_mediainfo and upload_results:
            for result in upload_results:
                attach_mediainfo(result, args.out_mediainfo, proxies)

        # Create log file for folder
        if args.log and upload_results:
            folder_path = os.path.normpath(args.path)
            folder_name = os.path.basename(folder_path)
            if not folder_name or folder_name == '.':
                folder_name = os.path.basename(os.getcwd())

            parent_dir = os.path.dirname(folder_path) if os.path.dirname(folder_path) else '.'
            folder_log_path = os.path.join(parent_dir, f"{folder_name}_links.txt")

            try:
                with open(folder_log_path, 'w', encoding='utf-8') as log_file:
                    for result in upload_results:
                        log_file.write(format_entry(result, args) + '\n')
                print(f"{Fore.CYAN}[>] saved {len(upload_results)} links to: {folder_log_path}{Style.RESET_ALL}")
            except Exception as e:
                print(f"{Fore.RED}[!] error saving links file: {str(e)}{Style.RESET_ALL}")

    else:
        print(f"{Fore.RED}[!] error: '{args.path}' invalid path{Style.RESET_ALL}")
        sys.exit(1)

    # Final summary
    if upload_results:
        print(f"\n{Fore.YELLOW}[>] uploads finished ({len(upload_results)}/{total_files_count}){Style.RESET_ALL}")
        for result in upload_results:
            print(f"{Fore.GREEN}[+] {format_entry(result, args)}{Style.RESET_ALL}")
    else:
        print(f"\n{Fore.RED}[!] no uploads completed successfully{Style.RESET_ALL}")
        sys.exit(1)
