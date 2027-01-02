import os
import re
import json
import time
import random
import ipaddress
import socket
import concurrent.futures
import tempfile
import shutil
import requests
import tldextract

from collections import Counter
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ==========================================================
# MyVideo v2.2 - GitHub Actions Edition
# 保留 v2.0 的采集与历史规则合并方式，增强诊断和数据保护
# ==========================================================

BASE_PATH = os.path.dirname(os.path.abspath(__file__))
JSON_DB = os.path.join(BASE_PATH, "db.json")
OUTPUT_FILE = os.path.join(BASE_PATH, "MyVideo.yml")
REPORT_FILE = os.path.join(BASE_PATH, "MyVideo_report.json")
ERROR_REPORT_FILE = os.path.join(BASE_PATH, "MyVideo_error_report.json")
DOMAIN_HEALTH_STATE_FILE = os.path.join(BASE_PATH, "MyVideo_domain_health.json")
DOMAIN_HEALTH_REPORT_FILE = os.path.join(BASE_PATH, "MyVideo_domain_health_report.json")
REMOVED_AUDIT_FILE = os.path.join(BASE_PATH, "MyVideo_removed.json")
BACKUP_FILE = os.path.join(BASE_PATH, "MyVideo.yml.bak")

MAX_PAGES = 30
REQUEST_TIMEOUT = (8, 30)       # connect, read
MAX_RESPONSE_SIZE = 8 * 1024 * 1024
PAGE_DELAY = (0.3, 0.8)
SITE_DELAY = (0.5, 1.2)
RETRY_TOTAL = 2                 # 最多额外重试 2 次
MIN_KEYWORD_COUNT = 2
MIN_KEYWORD_LENGTH = 5
MAX_KEYWORD_LENGTH = 40
HEALTH_WORKERS = 32
HEALTH_SOCKET_TIMEOUT = 2.5
SUSPECT_FAILURE_STREAK = 3
AUTO_DELETE_FAILURE_STREAK = 5
DNS_ANOMALY_MIN_DOMAINS = 5
DNS_ANOMALY_FAILURE_RATIO = 0.50
HEALTH_PORTS = (443, 80)

BLACKLIST = {
    "static", "api", "player", "image", "images", "img", "ts",
    "index", "script", "css", "js", "font", "fonts", "upload",
    "uploads", "admin", "localhost", "cdn", "www", "wap", "video",
    "play", "vod", "test", "demo", "null", "undefined", "cloudfront",
    "akamai", "doubleclick", "googlesyndication", "google-analytics"
}

# 常见静态资源/统计域名关键词，仅用于过滤明显非播放主机，不做宽泛 CDN 屏蔽
HOST_BLOCK_HINTS = (
    "google-analytics", "googletagmanager", "googlesyndication",
    "doubleclick", "facebook", "twitter", "analytics", "statistic"
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*"
}
RULE_TYPES = {"DOMAIN", "DOMAIN-SUFFIX", "DOMAIN-KEYWORD"}

EXTRACTOR = tldextract.TLDExtract(
    suffix_list_urls=(),
    include_psl_private_domains=True
)


def create_session():
    session = requests.Session()
    retry = Retry(
        total=RETRY_TOTAL,
        connect=RETRY_TOTAL,
        read=1,
        status=RETRY_TOTAL,
        backoff_factor=0.6,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
        raise_on_status=False,
        respect_retry_after_header=True
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.headers.update(HEADERS)
    return session


SESSION = create_session()


def normalize_host(host):
    if not host:
        return ""
    host = str(host).strip().lower().rstrip(".")
    try:
        return host.encode("idna").decode("ascii")
    except Exception:
        return ""


def valid_domain(domain):
    if not domain or len(domain) > 253 or "." not in domain:
        return False
    try:
        ipaddress.ip_address(domain)
        return False
    except ValueError:
        pass
    labels = domain.split(".")
    for label in labels:
        if len(label) > 63 or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label):
            return False
    return True


def get_root_domain(domain):
    domain = normalize_host(domain)
    if not valid_domain(domain):
        return None
    try:
        result = EXTRACTOR(domain)
        if result.domain and result.suffix:
            root = result.domain + "." + result.suffix
            return root if valid_domain(root) else None
    except Exception:
        pass
    return None


URL_PATTERN = re.compile(r"https?://[^\s\"'<>|,$#\\]+", re.IGNORECASE)


def extract_urls(value):
    if not value:
        return set()
    text = str(value).replace(r"\/", "/")
    urls = set()
    for match in URL_PATTERN.findall(text):
        url = match.strip().rstrip(".,;)]}")
        try:
            parsed = urlsplit(url)
            if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
                continue
            if parsed.username or parsed.password:
                continue
            urls.add(url)
        except Exception:
            continue
    return urls


def is_candidate_playback_host(host):
    host = normalize_host(host)
    if not valid_domain(host):
        return False
    if any(hint in host for hint in HOST_BLOCK_HINTS):
        return False
    labels = set(host.split("."))
    if labels.intersection({"localhost", "example", "invalid", "test"}):
        return False
    return True


def extract_domains_from_vod(vod):
    raw = vod.get("vod_play_url", "")
    domains = set()
    for url in extract_urls(raw):
        try:
            host = normalize_host(urlsplit(url).hostname)
            if is_candidate_playback_host(host):
                domains.add(host)
        except Exception:
            continue
    return domains


def validate_api_url(api):
    try:
        parsed = urlsplit(api)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            return False
        if parsed.username or parsed.password:
            return False
        if parsed.port and not (1 <= parsed.port <= 65535):
            return False
        return True
    except Exception:
        return False


def build_page_url(api, page):
    parsed = urlsplit(api)
    params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
              if k.lower() not in ("ac", "pg")]
    params.extend([("ac", "detail"), ("pg", str(page))])
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(params), ""))


def mask_url(url):
    """报告中隐藏常见密钥/令牌参数值。"""
    try:
        p = urlsplit(url)
        sensitive = {"token", "key", "auth", "sign", "password", "passwd", "secret", "access_token"}
        query = [(k, "***" if k.lower() in sensitive else v)
                 for k, v in parse_qsl(p.query, keep_blank_values=True)]
        return urlunsplit((p.scheme, p.netloc, p.path, urlencode(query), ""))
    except Exception:
        return "[URL 已隐藏]"


def sanitize_error_text(value):
    """清理异常文本中的 URL 查询参数，避免把 token 等参数写入报告。"""
    text = str(value or "")
    return URL_PATTERN.sub(lambda m: mask_url(m.group(0)), text)[:1000]


def classify_error(exc=None, status=None, preview=""):
    if status is not None:
        if status == 403:
            return "http_403_forbidden"
        if status == 404:
            return "http_404_not_found"
        if status == 429:
            return "http_429_rate_limited"
        if status >= 500:
            return "http_5xx_server_error"
        if status != 200:
            return "http_error"
    name = type(exc).__name__ if exc else ""
    message = str(exc or "").lower()
    if name == "SSLError" or "certificate verify failed" in message:
        return "ssl_certificate_error"
    if "name resolution" in message or "failed to resolve" in message or "getaddrinfo failed" in message:
        return "dns_resolution_error"
    if "timeout" in name.lower() or "timed out" in message:
        return "connection_timeout"
    if name in ("ConnectionError", "ProxyError"):
        return "connection_error"
    if "json" in name.lower() or "decode" in name.lower():
        return "invalid_json_or_html"
    if preview.lstrip().lower().startswith(("<!doctype html", "<html")):
        return "html_instead_of_json"
    return "request_or_parse_error"


def fetch_json(url):
    resp = None
    diagnostic = {
        "url": mask_url(url), "http_status": None, "final_url": None,
        "exception": None, "error": None, "error_type": None,
        "response_preview": "", "retry_limit": RETRY_TOTAL
    }
    try:
        resp = SESSION.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True, stream=True)
        diagnostic["http_status"] = resp.status_code
        diagnostic["final_url"] = mask_url(resp.url)
        original_host = normalize_host(urlsplit(url).hostname)
        final_host = normalize_host(urlsplit(resp.url).hostname)
        diagnostic["original_host"] = original_host or None
        diagnostic["final_host"] = final_host or None
        diagnostic["redirected"] = bool(getattr(resp, "history", []) or [])
        diagnostic["redirect_domain_changed"] = bool(original_host and final_host and original_host != final_host)
        diagnostic["redirect_count"] = len(getattr(resp, "history", []) or [])
        if resp.status_code != 200:
            diagnostic["error"] = f"HTTP 状态码为 {resp.status_code}"
            diagnostic["error_type"] = classify_error(status=resp.status_code)
            try:
                diagnostic["response_preview"] = sanitize_error_text(resp.text[:500])
            except Exception:
                pass
            return None, diagnostic

        length = resp.headers.get("Content-Length")
        if length:
            try:
                if int(length) > MAX_RESPONSE_SIZE:
                    diagnostic["error"] = f"响应超过 {MAX_RESPONSE_SIZE} 字节限制"
                    diagnostic["error_type"] = "response_too_large"
                    return None, diagnostic
            except ValueError:
                pass

        chunks, total = [], 0
        for chunk in resp.iter_content(65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_RESPONSE_SIZE:
                diagnostic["error"] = f"响应超过 {MAX_RESPONSE_SIZE} 字节限制"
                diagnostic["error_type"] = "response_too_large"
                return None, diagnostic
            chunks.append(chunk)
        body = b"".join(chunks)
        encoding = resp.encoding or "utf-8"
        decoded = body.decode(encoding, errors="replace")
        diagnostic["response_preview"] = sanitize_error_text(decoded[:500])
        try:
            data = json.loads(decoded)
        except json.JSONDecodeError as exc:
            diagnostic["exception"] = type(exc).__name__
            diagnostic["error"] = str(exc)
            diagnostic["error_type"] = "html_instead_of_json" if decoded.lstrip().lower().startswith(("<!doctype html", "<html", "<!--")) else "invalid_json"
            return None, diagnostic
        if not isinstance(data, dict):
            diagnostic["error"] = "JSON 根节点不是对象"
            diagnostic["error_type"] = "invalid_json_shape"
            return None, diagnostic
        return data, None
    except requests.RequestException as exc:
        diagnostic["exception"] = type(exc).__name__
        diagnostic["error"] = sanitize_error_text(exc)
        diagnostic["error_type"] = classify_error(exc=exc)
        return None, diagnostic
    except Exception as exc:
        diagnostic["exception"] = type(exc).__name__
        diagnostic["error"] = sanitize_error_text(exc)
        diagnostic["error_type"] = classify_error(exc=exc)
        return None, diagnostic
    finally:
        if resp is not None:
            resp.close()


def extract_keyword(root):
    if not root:
        return None
    label = root.split(".")[0].lower()
    if not (MIN_KEYWORD_LENGTH <= len(label) <= MAX_KEYWORD_LENGTH):
        return None
    if label in BLACKLIST or not re.fullmatch(r"[a-z0-9-]+", label):
        return None
    if not any(c.isalpha() for c in label):
        return None
    return label


def valid_keyword(keyword):
    return bool(keyword) and len(keyword) <= MAX_KEYWORD_LENGTH and bool(re.fullmatch(r"[a-z0-9._-]+", keyword))


def fetch_domains(api, domain_counter, keyword_counter, site_name):
    found_domains = set()
    success_pages = 0
    total_vod = 0
    errors = []
    page_results = []
    if not validate_api_url(api):
        errors.append({"site": site_name, "page": 1, "url": mask_url(api),
                       "error_type": "invalid_api_url", "error": "API 地址格式无效"})
        return False, found_domains, total_vod, success_pages, errors, page_results

    for page in range(1, MAX_PAGES + 1):
        url = build_page_url(api, page)
        data, diagnostic = fetch_json(url)
        if data is None:
            if diagnostic:
                diagnostic.update({"site": site_name, "page": page})
                errors.append(diagnostic)
            if success_pages:
                print(f" [P{page}失败/部分成功]", end="")
            else:
                print(f" [P{page}失败]", end="")
            break

        vod_list = data.get("list", [])
        if not isinstance(vod_list, list):
            errors.append({"site": site_name, "page": page, "url": mask_url(url),
                           "error_type": "invalid_list_shape", "error": "JSON 中 list 字段不是数组"})
            print(f" [P{page}格式异常]", end="")
            break
        if not vod_list:
            print(f" [P{page}结束]", end="", flush=True)
            break

        success_pages += 1
        page_vod = 0
        for vod in vod_list:
            if not isinstance(vod, dict):
                continue
            total_vod += 1
            page_vod += 1
            current_roots = set()
            for domain in extract_domains_from_vod(vod):
                found_domains.add(domain)
                domain_counter[domain] += 1
                root = get_root_domain(domain)
                if root:
                    found_domains.add(root)
                    current_roots.add(root)
            for root in current_roots:
                domain_counter[root] += 1
                keyword = extract_keyword(root)
                if keyword:
                    keyword_counter[keyword] += 1
        page_results.append({"page": page, "records": page_vod})
        print(f" [P{page}✓:{page_vod}条]", end="", flush=True)
        time.sleep(random.uniform(*PAGE_DELAY))

    return success_pages > 0, found_domains, total_vod, success_pages, errors, page_results


def load_existing_rules():
    rules = set()
    if not os.path.exists(OUTPUT_FILE):
        return rules
    print("📥 读取历史规则...")
    with open(OUTPUT_FILE, "r", encoding="utf-8-sig") as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if not line.startswith("-"):
                continue
            parts = [item.strip() for item in line[1:].split(",")]
            if len(parts) < 2:
                continue
            rule_type, value = parts[0].upper(), parts[1].lower()
            if rule_type not in RULE_TYPES:
                continue
            if rule_type in ("DOMAIN", "DOMAIN-SUFFIX"):
                value = normalize_host(value)
                if not valid_domain(value):
                    continue
            elif rule_type == "DOMAIN-KEYWORD" and not valid_keyword(value):
                continue
            rules.add((rule_type, value, tuple(parts[2:])))
    print(f"   历史规则: {len(rules)}")
    return rules


def generate_new_rules(domains, keyword_counter):
    new_rules = set()
    for domain in domains:
        domain = normalize_host(domain)
        if not valid_domain(domain):
            continue
        root = get_root_domain(domain)
        if root:
            new_rules.add(("DOMAIN-SUFFIX", root, ()))
        else:
            new_rules.add(("DOMAIN", domain, ()))
    for keyword, count in keyword_counter.items():
        if count >= MIN_KEYWORD_COUNT and valid_keyword(keyword):
            new_rules.add(("DOMAIN-KEYWORD", keyword, ()))
    return new_rules


def generate_yaml(rules):
    lines = ["# MyVideo Rule Set v2.2", "# Generated by GitHub Actions", "payload:"]
    order = {"DOMAIN": 1, "DOMAIN-SUFFIX": 2, "DOMAIN-KEYWORD": 3}
    for rule_type, value, extras in sorted(rules, key=lambda x: (order.get(x[0], 99), x[1], x[2])):
        line = f"  - {rule_type},{value}"
        if extras:
            line += "," + ",".join(extras)
        lines.append(line)
    return "\n".join(lines) + "\n"


def atomic_write(path, content):
    temp_path = None
    try:
        filename = os.path.basename(str(path))
        if filename == "MyVideo.yml":
            if not content.startswith("# MyVideo Rule Set v2.2\npayload:") and not content.startswith("# MyVideo Rule Set v2.2\n# Generated by GitHub Actions\npayload:"):
                raise ValueError("YAML 文件格式异常")
        elif filename.endswith(".json"):
            json.loads(content)
        if "\x00" in content:
            raise ValueError("发现非法字符")
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                         dir=BASE_PATH, prefix=".MyVideo_", suffix=".tmp", delete=False) as f:
            temp_path = f.name
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, path)
    except Exception:
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)
        raise


def write_json(path, data):
    atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2))



def load_health_state():
    if not os.path.exists(DOMAIN_HEALTH_STATE_FILE):
        return {"version": 2, "domains": {}, "retired_rules": {}}
    try:
        with open(DOMAIN_HEALTH_STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("domains"), dict):
            data.setdefault("retired_rules", {})
            if not isinstance(data["retired_rules"], dict):
                data["retired_rules"] = {}
            data["version"] = 2
            return data
    except Exception as exc:
        # 状态损坏时不能悄悄清空历史计数，否则可能造成误删。
        raise RuntimeError(f"域名健康状态文件损坏，已停止自动清理以保护规则：{exc}")
    raise RuntimeError("域名健康状态文件结构异常，已停止自动清理")


def load_removed_audit():
    if not os.path.exists(REMOVED_AUDIT_FILE):
        return {"version": 1, "events": []}
    try:
        with open(REMOVED_AUDIT_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("events"), list):
            data.setdefault("version", 1)
            return data
    except Exception as exc:
        raise RuntimeError(f"自动删除审计文件损坏，已停止自动清理：{exc}")
    raise RuntimeError("自动删除审计文件结构异常，已停止自动清理")


def historical_domains(rules):
    """仅检查 DOMAIN / DOMAIN-SUFFIX；不检查 DOMAIN-KEYWORD。"""
    result = set()
    for rule_type, value, _extras in rules:
        if rule_type in ("DOMAIN", "DOMAIN-SUFFIX"):
            host = normalize_host(value)
            if valid_domain(host):
                result.add(host)
    return sorted(result)


def probe_domain(domain):
    """只做系统 DNS + TCP 探测，不发送 HTTP 请求、不跟随跳转。"""
    try:
        records = socket.getaddrinfo(domain, None, type=socket.SOCK_STREAM)
        addresses = []
        for record in records:
            ip = record[4][0]
            if ip not in addresses:
                addresses.append(ip)
        if not addresses:
            return {"status": "dns_failed", "ips": [], "open_ports": [], "detail": "DNS 未返回地址"}

        open_ports = []
        attempted = []
        for ip in addresses[:4]:
            for port in HEALTH_PORTS:
                attempted.append({"ip": ip, "port": port})
                try:
                    with socket.create_connection((ip, port), timeout=HEALTH_SOCKET_TIMEOUT):
                        open_ports.append(port)
                except OSError:
                    continue
            if open_ports:
                break
        return {
            "status": "reachable" if open_ports else "tcp_unreachable",
            "ips": addresses[:4], "open_ports": sorted(set(open_ports)),
            "attempted": attempted
        }
    except socket.gaierror as exc:
        return {"status": "dns_failed", "ips": [], "open_ports": [],
                "detail": f"{type(exc).__name__}: {str(exc)[:300]}"}
    except Exception as exc:
        return {"status": "probe_error", "ips": [], "open_ports": [],
                "detail": f"{type(exc).__name__}: {str(exc)[:300]}"}


def _rule_key(rule):
    return json.dumps([rule[0], rule[1], list(rule[2])], ensure_ascii=False, separators=(",", ":"))


def check_historical_domain_health(rules, additional_rules=None, allow_mutation=True):
    """检测活动规则及已删除规则；返回报告、最终规则、待写入状态和审计。"""
    additional_rules = set(additional_rules or set())
    state = load_health_state()
    audit = load_removed_audit()
    state_domains = state.setdefault("domains", {})
    retired_rules = state.setdefault("retired_rules", {})
    run_id = os.environ.get("GITHUB_RUN_ID") or f"local-{int(time.time())}"
    checked_at = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())

    active_domain_rules = {}
    for rule in rules:
        if rule[0] in ("DOMAIN", "DOMAIN-SUFFIX"):
            active_domain_rules.setdefault(normalize_host(rule[1]), []).append(rule)

    retired_by_domain = {}
    for key, record in list(retired_rules.items()):
        try:
            raw = record.get("rule")
            rule = (raw[0], raw[1], tuple(raw[2] or []))
            if rule[0] in ("DOMAIN", "DOMAIN-SUFFIX") and valid_domain(normalize_host(rule[1])):
                retired_by_domain.setdefault(normalize_host(rule[1]), []).append((key, rule, record))
        except Exception:
            # 无法识别的退休记录不参与自动恢复，也不删除其审计信息。
            continue

    domains = sorted(set(active_domain_rules) | set(retired_by_domain))
    total_domains = len(domains)
    print(f"\n🔎 历史域名健康检测：{total_domains} 个活动/待恢复域名")
    print(f"   并发线程：{HEALTH_WORKERS} | 检测项目：系统 DNS + TCP 443/80")
    results_by_domain = {}
    completed = 0

    if total_domains:
        with concurrent.futures.ThreadPoolExecutor(max_workers=HEALTH_WORKERS) as pool:
            future_to_domain = {
                pool.submit(probe_domain, domain): domain
                for domain in domains
            }

            for future in concurrent.futures.as_completed(future_to_domain):
                domain = future_to_domain[future]
                try:
                    probe = future.result()
                except Exception as exc:
                    probe = {
                        "status": "probe_error",
                        "ips": [],
                        "open_ports": [],
                        "detail": f"{type(exc).__name__}: {str(exc)[:300]}"
                    }

                results_by_domain[domain] = probe
                completed += 1

                status = probe.get("status", "probe_error")
                if status == "reachable":
                    result_text = f"DNS正常 | TCP可达:{','.join(str(p) for p in probe.get('open_ports', []))}"
                elif status == "tcp_unreachable":
                    result_text = "DNS正常 | TCP 443/80不可达"
                elif status == "dns_failed":
                    result_text = "DNS失败"
                else:
                    result_text = f"检测异常:{status}"

                print(
                    f"   [{completed:04d}/{total_domains:04d}] {domain:<45} {result_text}",
                    flush=True
                )

    # 按原始域名排序恢复结果顺序，保持后续状态处理与报告顺序稳定。
    results = [results_by_domain[domain] for domain in domains]

    dns_failures = sum(1 for result in results if result.get("status") == "dns_failed")
    anomaly = (len(domains) >= DNS_ANOMALY_MIN_DOMAINS and
               dns_failures / max(1, len(domains)) >= DNS_ANOMALY_FAILURE_RATIO)
    mutation_allowed = bool(allow_mutation and not anomaly)
    if anomaly:
        print("⚠️ 本轮 DNS 失败比例异常偏高，按 DNS 故障保护处理：不累计、不删除、不恢复")
    if not allow_mutation:
        print("⚠️ 本轮所有资源站 API 均失败：仅生成检测报告，不更新计数、不执行删除/恢复")

    protected_domains = {
        normalize_host(rule[1]) for rule in additional_rules
        if rule[0] in ("DOMAIN", "DOMAIN-SUFFIX")
    }
    final_rules = set(rules) | additional_rules
    entries = []
    counts = Counter()
    deleted_rules = []
    restored_rules = []
    last_rule_protected = 0
    state_changed = False

    for domain, probe in zip(domains, results):
        previous = state_domains.get(domain, {})
        if not isinstance(previous, dict):
            previous = {}
        streak = int(previous.get("dns_fail_streak", 0) or 0)
        last_failure_run = previous.get("last_dns_failure_run_id", previous.get("last_run_id"))
        status = probe.get("status", "probe_error")

        if mutation_allowed:
            if status == "dns_failed":
                if last_failure_run != run_id:
                    streak += 1
                    previous["last_dns_failure_run_id"] = run_id
                    state_changed = True
            elif status in ("reachable", "tcp_unreachable"):
                if streak != 0:
                    state_changed = True
                streak = 0

        if status == "dns_failed" and streak >= AUTO_DELETE_FAILURE_STREAK:
            label = "auto_delete_threshold_reached"
        elif status == "dns_failed" and streak >= SUSPECT_FAILURE_STREAK:
            label = "suspected_stale"
        elif status == "dns_failed":
            label = "dns_temporary_or_unresolved"
        elif status == "tcp_unreachable":
            label = "dns_ok_tcp_unreachable"
        elif status == "reachable":
            label = "reachable"
        else:
            label = "probe_error"

        if mutation_allowed and status == "dns_failed" and streak >= AUTO_DELETE_FAILURE_STREAK:
            # 新 API 本轮仍发现该域名时，优先保留，避免误删正在使用的域名。
            if domain not in protected_domains and domain in active_domain_rules:
                domain_rules = [rule for rule in active_domain_rules[domain] if rule in final_rules]
                remaining_rules = final_rules.difference(domain_rules)
                # 永远不把规则集清空，避免生成不可用的空规则集。
                if domain_rules and not remaining_rules:
                    last_rule_protected += 1
                else:
                    for rule in domain_rules:
                        final_rules.discard(rule)
                        key = _rule_key(rule)
                        record = {
                            "rule": [rule[0], rule[1], list(rule[2])],
                            "removed_at": checked_at,
                            "reason": "dns_failed_5_independent_runs",
                            "dns_fail_streak": streak,
                            "last_run_id": run_id
                        }
                        retired_rules[key] = record
                        event = {"action": "deleted", "at": checked_at, **record}
                        audit["events"].append(event)
                        deleted_rules.append(record["rule"])
                        state_changed = True
                        print(
                            f"   🗑️ 自动删除规则：{rule[0]},{rule[1]} "
                            f"(连续 DNS 失败 {streak} 次)",
                            flush=True
                        )

        if mutation_allowed and status in ("reachable", "tcp_unreachable"):
            # DNS 已恢复即可恢复原规则；TCP 不通不影响 DNS 恢复判定。
            for key, rule, record in retired_by_domain.get(domain, []):
                if key not in retired_rules:
                    continue
                if domain not in protected_domains:
                    final_rules.add(rule)
                retired_rules.pop(key, None)
                restored_record = {
                    "rule": [rule[0], rule[1], list(rule[2])],
                    "restored_at": checked_at,
                    "reason": "dns_resolved_again",
                    "previous_removed_at": record.get("removed_at")
                }
                audit["events"].append({"action": "restored", "at": checked_at, **restored_record})
                restored_rules.append(restored_record["rule"])
                state_changed = True
                print(
                    f"   ♻️ 恢复规则：{rule[0]},{rule[1]} (DNS 已恢复)",
                    flush=True
                )

        state_domains[domain] = {
            **previous,
            "dns_fail_streak": streak,
            "last_status": status,
            "last_label": label,
            "last_checked": checked_at,
            "last_observed_run_id": run_id
        }
        if mutation_allowed:
            state_changed = True

        entries.append({"domain": domain, **probe, "dns_fail_streak": streak, "label": label})
        counts[label] += 1

    if mutation_allowed:
        state["version"] = 2
        state["updated_at"] = checked_at
        state["last_run_id"] = run_id

    report = {
        "version": "2.2-auto-clean",
        "generated_at": checked_at,
        "run_id": run_id,
        "policy": {
            "scope": ["DOMAIN", "DOMAIN-SUFFIX"],
            "excluded": ["DOMAIN-KEYWORD"],
            "checks": ["system_dns", "tcp_443", "tcp_80"],
            "http_requests": False,
            "auto_delete": True,
            "auto_restore": True,
            "suspected_stale_after_independent_runs": SUSPECT_FAILURE_STREAK,
            "delete_after_independent_dns_failures": AUTO_DELETE_FAILURE_STREAK,
            "global_dns_anomaly_guard": {
                "minimum_domains": DNS_ANOMALY_MIN_DOMAINS,
                "failure_ratio": DNS_ANOMALY_FAILURE_RATIO
            },
            "mutation_allowed_this_run": mutation_allowed,
            "api_collection_success_required": True
        },
        "statistics": {
            "checked_domains": len(domains),
            "dns_failures": dns_failures,
            "dns_anomaly_guard_triggered": anomaly,
            "deleted_rules": len(deleted_rules),
            "restored_rules": len(restored_rules),
            "last_rule_protected": last_rule_protected,
            **dict(counts)
        },
        "deleted_rules": deleted_rules,
        "restored_rules": restored_rules,
        "domains": entries
    }
    print("   健康检测统计：" + " | ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    print(f"   本轮自动删除：{len(deleted_rules)} 条；自动恢复：{len(restored_rules)} 条；最后一条规则保护：{last_rule_protected}")
    return report, final_rules, state, audit

def generate():
    print("=" * 62)
    print("       MyVideo v2.2 GitHub Actions Edition")
    print("       动态启停 / 失败诊断 / 历史域名健康检测 / 规则保护")
    print("=" * 62)
    if not os.path.exists(JSON_DB):
        raise RuntimeError("db.json 不存在")
    with open(JSON_DB, "r", encoding="utf-8-sig") as f:
        db = json.load(f)
    sites = db.get("sites", []) if isinstance(db, dict) else []
    if not isinstance(sites, list) or not sites:
        raise RuntimeError("db.json 中没有有效 sites 列表")

    # 仅 active 不为 False 的站点参与采集；缺省 active 视为启用，兼容旧配置
    configured_sites = [s for s in sites if isinstance(s, dict)]
    active_sites = [s for s in configured_sites if s.get("active", True) is not False]
    disabled_sites = [s for s in configured_sites if s.get("active", True) is False]
    if not active_sites:
        raise RuntimeError("没有启用的资源站，已停止运行并保护历史规则")

    old_rules = load_existing_rules()
    domain_counter = Counter()
    keyword_counter = Counter()
    all_new_domains = set()
    total_success = total_pages = total_vod = 0
    failed_sites, site_results, all_errors = [], [], []

    print(f"配置接口: {len(configured_sites)} | 启用: {len(active_sites)} | 停用: {len(disabled_sites)}")
    print(f"最大分页: {MAX_PAGES}\n")

    for index, site in enumerate(configured_sites, 1):
        name = str(site.get("name", "未命名"))[:30]
        api = str(site.get("api", "")).strip()
        if site.get("active", True) is False:
            print(f"[{index:03d}/{len(configured_sites):03d}] {name:<18} ⏭ 已停用")
            site_results.append({"name": name, "status": "disabled", "pages": 0, "vod_records": 0, "domains": 0, "errors": []})
            continue

        print(f"[{index:03d}/{len(configured_sites):03d}] {name:<18}", end="", flush=True)
        ok, domains, vod_count, pages, errors, page_results = fetch_domains(
            api, domain_counter, keyword_counter, name
        )
        all_errors.extend(errors)
        if ok:
            total_success += 1
            total_pages += pages
            total_vod += vod_count
            all_new_domains.update(domains)
            status = "partial" if errors else "success"
            print(f" {'⚠️ 部分成功' if errors else '✅'} {pages}页 | {vod_count}条记录 | {len(domains)}个域名", flush=True)
            site_results.append({"name": name, "status": status, "pages": pages,
                                 "vod_records": vod_count, "domains": len(domains),
                                 "errors": errors, "page_details": page_results})
        else:
            print(" ❌ 采集失败", flush=True)
            failed_sites.append(name)
            site_results.append({"name": name, "status": "failed", "pages": 0,
                                 "vod_records": 0, "domains": 0, "errors": errors})
        time.sleep(random.uniform(*SITE_DELAY))

    # 先构造本轮 API 发现的规则；这些域名本轮被重新发现时，禁止删除。
    new_rules = generate_new_rules(all_new_domains, keyword_counter)

    # 全部 API 失败时仍探测并生成报告，但禁止累计失败、删除或恢复。
    health_report, cleaned_rules, health_state, removed_audit = check_historical_domain_health(
        old_rules,
        additional_rules=new_rules,
        allow_mutation=(total_success > 0)
    )

    # 先写诊断报告：即使所有接口失败，也能保留错误原因
    stats = {
        "configured_sites": len(configured_sites),
        "active_sites": len(active_sites),
        "disabled_sites": len(disabled_sites),
        "total_sites": len(active_sites),
        "successful_sites": total_success,
        "partial_sites": sum(1 for s in site_results if s["status"] == "partial"),
        "failed_sites": len(failed_sites),
        "successful_pages": total_pages,
        "vod_records": total_vod,
        "discovered_domains": len(all_new_domains),
        "discovered_keywords": len(keyword_counter),
        "historical_rules": len(old_rules),
        "health_checked_domains": health_report["statistics"].get("checked_domains", 0),
        "health_suspected_stale": health_report["statistics"].get("suspected_stale", 0)
    }
    generated_at = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
    report = {"version": "2.2", "generated_at": generated_at, "statistics": stats,
              "failed_sites": failed_sites, "top_domains": domain_counter.most_common(100),
              "top_keywords": keyword_counter.most_common(100), "sites": site_results}
    error_report = {"version": "2.2", "generated_at": generated_at,
                    "error_count": len(all_errors), "errors": all_errors}
    write_json(REPORT_FILE, report)
    write_json(ERROR_REPORT_FILE, error_report)

    print("\n" + "-" * 62)
    print(f"成功接口: {total_success}/{len(active_sites)} | 停用: {len(disabled_sites)} | 失败: {len(failed_sites)}")
    print(f"成功页数: {total_pages} | 影视记录: {total_vod} | 发现域名: {len(all_new_domains)}")

    # 全部失败时不覆盖 MyVideo.yml，也不提交健康计数/清理状态。
    if total_success == 0:
        write_json(DOMAIN_HEALTH_REPORT_FILE, health_report)
        # 写出原样状态/审计文件，确保 Actions 有完整产物；不累计失败次数。
        write_json(DOMAIN_HEALTH_STATE_FILE, health_state)
        write_json(REMOVED_AUDIT_FILE, removed_audit)
        raise RuntimeError("全部启用 API 采集失败；已生成诊断报告并保护原有规则及清理状态")

    final_rules = cleaned_rules
    rule_stats = Counter(rule[0] for rule in new_rules)
    stats.update({
        "new_domain_rules": len(new_rules),
        "new_exact_rules": rule_stats["DOMAIN"],
        "new_suffix_rules": rule_stats["DOMAIN-SUFFIX"],
        "new_keyword_rules": rule_stats["DOMAIN-KEYWORD"],
        "final_rules": len(final_rules)
    })
    stats.update({
        "auto_deleted_rules": health_report["statistics"].get("deleted_rules", 0),
        "auto_restored_rules": health_report["statistics"].get("restored_rules", 0),
        "health_dns_anomaly_guard": health_report["statistics"].get("dns_anomaly_guard_triggered", False)
    })
    report["statistics"] = stats
    write_json(REPORT_FILE, report)
    write_json(DOMAIN_HEALTH_REPORT_FILE, health_report)

    # 规则文件有变化时，先备份当前生产规则，再原子替换。
    if final_rules != old_rules:
        if os.path.exists(OUTPUT_FILE):
            shutil.copy2(OUTPUT_FILE, BACKUP_FILE)
        atomic_write(OUTPUT_FILE, generate_yaml(final_rules))

    # 只有规则文件写入成功后才提交健康状态和审计记录，避免状态先行。
    write_json(DOMAIN_HEALTH_STATE_FILE, health_state)
    write_json(REMOVED_AUDIT_FILE, removed_audit)

    print("\n" + "=" * 62)
    print("          MyVideo v2.2 更新完成")
    print("=" * 62)
    print(f"历史规则: {len(old_rules)} | 新增规则: {len(new_rules)} | 最终规则: {len(final_rules)}")
    print(f"精确规则: {rule_stats['DOMAIN']} | 后缀规则: {rule_stats['DOMAIN-SUFFIX']} | 关键词: {rule_stats['DOMAIN-KEYWORD']}")
    print("输出文件: MyVideo.yml / MyVideo_report.json / MyVideo_error_report.json")
    print("健康文件: MyVideo_domain_health.json / MyVideo_domain_health_report.json")
    print("清理记录: MyVideo_removed.json | 规则备份: MyVideo.yml.bak")
    print("✅ 采集任务成功")


if __name__ == "__main__":
    generate()
