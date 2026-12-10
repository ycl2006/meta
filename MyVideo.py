import os
import re
import json
import time
import random
import ipaddress
import tempfile
import requests
import tldextract

from collections import Counter
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


# ==========================================================
# MyVideo v2.0 - GitHub Actions Edition
# ==========================================================

BASE_PATH = os.path.dirname(os.path.abspath(__file__))

JSON_DB = os.path.join(BASE_PATH, "db.json")
OUTPUT_FILE = os.path.join(BASE_PATH, "MyVideo.yml")
REPORT_FILE = os.path.join(BASE_PATH, "MyVideo_report.json")
ERROR_REPORT_FILE = os.path.join(BASE_PATH, "MyVideo_error_report.json")

MAX_PAGES = 20
REQUEST_TIMEOUT = (5, 15)
MAX_RESPONSE_SIZE = 8 * 1024 * 1024

PAGE_DELAY = (0.3, 0.8)
SITE_DELAY = (0.5, 1.2)

MIN_KEYWORD_COUNT = 2
MIN_KEYWORD_LENGTH = 5
MAX_KEYWORD_LENGTH = 40

BLACKLIST = {
    "static", "api", "player", "image", "images",
    "img", "ts", "index", "script", "css", "js",
    "font", "fonts", "upload", "uploads", "admin",
    "localhost", "cdn", "www", "wap", "video",
    "play", "vod", "test", "demo", "null",
    "undefined", "cloudfront", "akamai"
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*"
}

RULE_TYPES = {
    "DOMAIN",
    "DOMAIN-SUFFIX",
    "DOMAIN-KEYWORD"
}


# ==========================================================
# 1. 公共后缀数据库
# 使用 tldextract 自带 PSL，禁止运行时联网下载
# ==========================================================

EXTRACTOR = tldextract.TLDExtract(
    suffix_list_urls=(),
    include_psl_private_domains=True
)


# ==========================================================
# 2. HTTP 会话
# ==========================================================

def create_session():

    session = requests.Session()

    retry = Retry(
        total=3,
        connect=3,
        read=2,
        backoff_factor=0.8,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
        raise_on_status=False
    )

    adapter = HTTPAdapter(
        max_retries=retry,
        pool_connections=10,
        pool_maxsize=10
    )

    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.headers.update(HEADERS)

    return session


SESSION = create_session()


# ==========================================================
# 3. 域名标准化
# ==========================================================

def normalize_host(host):

    if not host:
        return ""

    host = str(host).strip().lower().rstrip(".")

    try:
        host = host.encode("idna").decode("ascii")
    except Exception:
        return ""

    return host


def valid_domain(domain):

    if not domain or len(domain) > 253:
        return False

    try:
        ipaddress.ip_address(domain)
        return False
    except ValueError:
        pass

    if "." not in domain:
        return False

    labels = domain.split(".")

    for label in labels:

        if len(label) > 63:
            return False

        if not re.fullmatch(
            r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?",
            label
        ):
            return False

    return True


def get_root_domain(domain):

    domain = normalize_host(domain)

    if not valid_domain(domain):
        return None

    try:

        result = EXTRACTOR(domain)

        if not result.domain or not result.suffix:
            return None

        root = result.domain + "." + result.suffix

        if valid_domain(root):
            return root

    except Exception:
        pass

    return None


# ==========================================================
# 4. URL 提取
# ==========================================================

URL_PATTERN = re.compile(
    r"https?://[^\s\"'<>|,$#\\]+",
    re.IGNORECASE
)


def extract_urls(text):

    if not text:
        return set()

    text = str(text).replace(r"\/", "/")

    urls = set()

    for match in URL_PATTERN.findall(text):

        url = match.strip().rstrip(".,;)]}")

        try:

            parsed = urlsplit(url)

            if parsed.scheme.lower() not in ("http", "https"):
                continue

            if not parsed.hostname:
                continue

            if parsed.username or parsed.password:
                continue

            urls.add(url)

        except Exception:
            continue

    return urls


def extract_domains_from_vod(vod):

    raw = vod.get("vod_play_url", "")

    domains = set()

    for url in extract_urls(raw):

        try:

            host = normalize_host(
                urlsplit(url).hostname
            )

            if valid_domain(host):
                domains.add(host)

        except Exception:
            continue

    return domains


# ==========================================================
# 5. API 地址及分页
# ==========================================================

def validate_api_url(api):

    try:

        parsed = urlsplit(api)

        if parsed.scheme.lower() not in ("http", "https"):
            return False

        if not parsed.hostname:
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

    params = parse_qsl(
        parsed.query,
        keep_blank_values=True
    )

    # 保留原有参数，替换 ac 和 pg
    params = [
        (k, v) for k, v in params
        if k.lower() not in ("ac", "pg")
    ]

    params.extend([
        ("ac", "detail"),
        ("pg", str(page))
    ])

    return urlunsplit((
        parsed.scheme,
        parsed.netloc,
        parsed.path,
        urlencode(params),
        ""
    ))


def safe_request_url(url):
    """隐藏 URL 中可能包含的密钥类查询参数。"""
    try:
        parsed = urlsplit(url)
        sensitive = ("token", "key", "auth", "password", "passwd", "secret", "sign", "access")
        params = []
        for key, value in parse_qsl(parsed.query, keep_blank_values=True):
            if any(word in key.lower() for word in sensitive):
                value = "***"
            params.append((key, value))
        return urlunsplit((
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            urlencode(params),
            ""
        ))
    except Exception:
        return "<URL隐藏失败>"


def get_retry_count(resp):
    """尽可能从 urllib3 响应中读取实际发生的重试次数。"""
    try:
        retries = resp.raw.retries
        return len(getattr(retries, "history", ()))
    except Exception:
        return None


def fetch_json(url):
    """
    返回 (data, diagnostic)。
    diagnostic 为 None 表示请求及 JSON 解析成功。
    """
    resp = None
    retry_count = None
    safe_url = safe_request_url(url)

    try:
        resp = SESSION.get(
            url,
            timeout=REQUEST_TIMEOUT,
            allow_redirects=True,
            stream=True
        )
        retry_count = get_retry_count(resp)

        if resp.status_code != 200:
            try:
                preview_bytes = next(resp.iter_content(512), b"")
                preview = preview_bytes.decode(
                    resp.encoding or "utf-8",
                    errors="replace"
                )[:500]
            except Exception as preview_error:
                preview = f"<读取响应摘要失败: {type(preview_error).__name__}>"

            return None, {
                "url": safe_url,
                "http_status": resp.status_code,
                "final_url": safe_request_url(resp.url),
                "exception": "HTTPStatusError",
                "error": f"HTTP 状态码为 {resp.status_code}",
                "retry_count": retry_count,
                "response_preview": preview
            }

        length = resp.headers.get("Content-Length")
        if length:
            try:
                if int(length) > MAX_RESPONSE_SIZE:
                    return None, {
                        "url": safe_url,
                        "http_status": resp.status_code,
                        "exception": "ResponseTooLarge",
                        "error": f"响应声明大小超过限制 ({MAX_RESPONSE_SIZE} bytes)",
                        "retry_count": retry_count,
                        "response_preview": ""
                    }
            except ValueError:
                pass

        chunks = []
        total = 0

        for chunk in resp.iter_content(65536):
            if not chunk:
                continue

            total += len(chunk)
            if total > MAX_RESPONSE_SIZE:
                return None, {
                    "url": safe_url,
                    "http_status": resp.status_code,
                    "exception": "ResponseTooLarge",
                    "error": f"实际响应大小超过限制 ({MAX_RESPONSE_SIZE} bytes)",
                    "retry_count": retry_count,
                    "response_preview": ""
                }

            chunks.append(chunk)

        raw = b"".join(chunks)
        decoded = raw.decode(
            resp.encoding or "utf-8",
            errors="replace"
        )

        try:
            return json.loads(decoded), None
        except json.JSONDecodeError as exc:
            return None, {
                "url": safe_url,
                "http_status": resp.status_code,
                "final_url": safe_request_url(resp.url),
                "exception": "JSONDecodeError",
                "error": f"{exc.msg} (line {exc.lineno}, column {exc.colno})",
                "retry_count": retry_count,
                "response_preview": decoded[:500]
            }

    except requests.exceptions.Timeout as exc:
        return None, {
            "url": safe_url,
            "http_status": getattr(resp, "status_code", None),
            "exception": type(exc).__name__,
            "error": str(exc) or "请求超时",
            "retry_count": retry_count,
            "response_preview": ""
        }

    except requests.exceptions.ConnectionError as exc:
        return None, {
            "url": safe_url,
            "http_status": getattr(resp, "status_code", None),
            "exception": type(exc).__name__,
            "error": str(exc)[:1000],
            "retry_count": retry_count,
            "response_preview": ""
        }

    except requests.exceptions.RequestException as exc:
        return None, {
            "url": safe_url,
            "http_status": getattr(resp, "status_code", None),
            "exception": type(exc).__name__,
            "error": str(exc)[:1000],
            "retry_count": retry_count,
            "response_preview": ""
        }

    except Exception as exc:
        return None, {
            "url": safe_url,
            "http_status": getattr(resp, "status_code", None),
            "exception": type(exc).__name__,
            "error": str(exc)[:1000] or repr(exc),
            "retry_count": retry_count,
            "response_preview": ""
        }

    finally:
        if resp is not None:
            resp.close()

# ==========================================================
# 6. 动态关键词
# ==========================================================

def extract_keyword(root):

    if not root:
        return None

    label = root.split(".")[0].lower()

    if len(label) < MIN_KEYWORD_LENGTH:
        return None

    if len(label) > MAX_KEYWORD_LENGTH:
        return None

    if label in BLACKLIST:
        return None

    if not re.fullmatch(r"[a-z0-9-]+", label):
        return None

    if not any(c.isalpha() for c in label):
        return None

    return label


def valid_keyword(keyword):

    return (
        bool(keyword)
        and len(keyword) <= MAX_KEYWORD_LENGTH
        and bool(re.fullmatch(r"[a-z0-9._-]+", keyword))
    )


# ==========================================================
# 7. 多页深度采集
# ==========================================================

def fetch_domains(api, domain_counter, keyword_counter, site_name="未命名"):
    found_domains = set()
    success_pages = 0
    total_vod = 0
    errors = []

    if not validate_api_url(api):
        errors.append({
            "site": site_name,
            "page": None,
            "url": safe_request_url(api),
            "http_status": None,
            "exception": "InvalidAPIURL",
            "error": "API 地址格式无效",
            "retry_count": 0,
            "response_preview": ""
        })
        return False, found_domains, 0, 0, errors

    for page in range(1, MAX_PAGES + 1):
        page_url = build_page_url(api, page)
        data, fetch_error = fetch_json(page_url)

        if fetch_error is not None:
            fetch_error.update({
                "site": site_name,
                "page": page
            })
            errors.append(fetch_error)

            status_text = (
                f"HTTP {fetch_error['http_status']}"
                if fetch_error.get("http_status") is not None
                else fetch_error.get("exception", "请求失败")
            )
            print(f" [P{page}失败: {status_text}]", end="")
            break

        if not isinstance(data, dict):
            errors.append({
                "site": site_name,
                "page": page,
                "url": safe_request_url(page_url),
                "http_status": 200,
                "exception": "InvalidJSONStructure",
                "error": f"JSON 顶层应为对象，实际为 {type(data).__name__}",
                "retry_count": 0,
                "response_preview": repr(data)[:500]
            })
            print(f" [P{page}格式异常: JSON顶层不是对象]", end="")
            break

        if "list" not in data:
            errors.append({
                "site": site_name,
                "page": page,
                "url": safe_request_url(page_url),
                "http_status": 200,
                "exception": "MissingListField",
                "error": "JSON 响应中缺少 list 字段",
                "retry_count": 0,
                "response_preview": json.dumps(data, ensure_ascii=False)[:500]
            })
            print(f" [P{page}格式异常: 缺少list字段]", end="")
            break

        vod_list = data.get("list")

        if not isinstance(vod_list, list):
            errors.append({
                "site": site_name,
                "page": page,
                "url": safe_request_url(page_url),
                "http_status": 200,
                "exception": "InvalidListField",
                "error": f"JSON 的 list 字段应为数组，实际为 {type(vod_list).__name__}",
                "retry_count": 0,
                "response_preview": json.dumps(data, ensure_ascii=False)[:500]
            })
            print(f" [P{page}格式异常: list不是数组]", end="")
            break

        # 空数组表示正常到达分页末尾，不视为错误
        if not vod_list:
            break

        success_pages += 1

        for vod in vod_list:
            if not isinstance(vod, dict):
                continue

            total_vod += 1
            current_domains = extract_domains_from_vod(vod)
            current_roots = set()

            for domain in current_domains:
                found_domains.add(domain)
                domain_counter[domain] += 1

                root = get_root_domain(domain)
                if root:
                    found_domains.add(root)
                    current_roots.add(root)

            # 同一条影视记录中，同一注册域名只计一次
            for root in current_roots:
                domain_counter[root] += 1

                keyword = extract_keyword(root)
                if keyword:
                    keyword_counter[keyword] += 1

        time.sleep(random.uniform(*PAGE_DELAY))

    return (
        success_pages > 0,
        found_domains,
        total_vod,
        success_pages,
        errors
    )

# ==========================================================
# 8. 历史规则读取
# 保留原始规则类型和附加参数
# ==========================================================

def load_existing_rules():

    rules = set()

    if not os.path.exists(OUTPUT_FILE):
        return rules

    print("📥 读取历史规则...")

    with open(
        OUTPUT_FILE,
        "r",
        encoding="utf-8-sig"
    ) as f:

        for line in f:

            line = line.split("#", 1)[0].strip()

            if not line.startswith("-"):
                continue

            parts = [
                item.strip()
                for item in line[1:].split(",")
            ]

            if len(parts) < 2:
                continue

            rule_type = parts[0].upper()
            value = parts[1].lower()

            if rule_type not in RULE_TYPES:
                continue

            if rule_type in ("DOMAIN", "DOMAIN-SUFFIX"):

                value = normalize_host(value)

                if not valid_domain(value):
                    continue

            elif rule_type == "DOMAIN-KEYWORD":

                if not valid_keyword(value):
                    continue

            extras = tuple(parts[2:])

            rules.add((rule_type, value, extras))

    print(f"   历史规则: {len(rules)}")

    return rules


# ==========================================================
# 9. 新规则生成
# ==========================================================

def generate_new_rules(domains, keyword_counter):

    new_rules = set()

    for domain in domains:

        domain = normalize_host(domain)

        if not valid_domain(domain):
            continue

        root = get_root_domain(domain)

        if root:
            new_rules.add(
                ("DOMAIN-SUFFIX", root, ())
            )
        else:
            new_rules.add(
                ("DOMAIN", domain, ())
            )

    # 动态关键词，至少出现两条独立影视记录
    for keyword, count in keyword_counter.items():

        if count < MIN_KEYWORD_COUNT:
            continue

        if not valid_keyword(keyword):
            continue

        new_rules.add(
            ("DOMAIN-KEYWORD", keyword, ())
        )

    return new_rules


# ==========================================================
# 10. YAML 生成
# ==========================================================

def generate_yaml(rules):

    lines = [
        "# MyVideo Rule Set v2.0",
        "# Generated by GitHub Actions",
        "payload:"
    ]

    order = {
        "DOMAIN": 1,
        "DOMAIN-SUFFIX": 2,
        "DOMAIN-KEYWORD": 3
    }

    sorted_rules = sorted(
        rules,
        key=lambda x: (
            order.get(x[0], 99),
            x[1],
            x[2]
        )
    )

    for rule_type, value, extras in sorted_rules:

        line = f"  - {rule_type},{value}"

        if extras:
            line += "," + ",".join(extras)

        lines.append(line)

    return "\n".join(lines) + "\n"



# ==========================================================
# 11. 原子写入
# ==========================================================

def atomic_write(path, content):

    temp_path = None

    try:

        # 根据目标文件类型分别校验
        filename = os.path.basename(str(path))

        if filename == "MyVideo.yml":

            if not (
                content.startswith("payload:\n")
                or content.startswith("# MyVideo Rule Set v2.0\n")
            ):
                raise ValueError("YAML 文件格式异常")

        elif filename.endswith(".json"):

            import json
            json.loads(content)

        if "\x00" in content:
            raise ValueError("发现非法字符")

        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=BASE_PATH,
            prefix=".MyVideo_",
            suffix=".tmp",
            delete=False
        ) as f:

            temp_path = f.name

            f.write(content)
            f.flush()
            os.fsync(f.fileno())

        os.replace(temp_path, path)

    except Exception:

        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)

        raise


# ==========================================================
# 12. 采集报告
# ==========================================================

def write_report(report):

    content = json.dumps(
        report,
        ensure_ascii=False,
        indent=2
    )

    atomic_write(REPORT_FILE, content)


# ==========================================================
# 13. 主程序
# ==========================================================

def generate():

    print("=" * 58)
    print("       MyVideo v2.0 GitHub Edition")
    print("       深度采集 / 动态关键词 / 历史保护")
    print("=" * 58)

    if not os.path.exists(JSON_DB):
        raise RuntimeError("db.json 不存在")

    # 读取历史规则
    old_rules = load_existing_rules()

    # 读取 API 数据库
    with open(
        JSON_DB,
        "r",
        encoding="utf-8-sig"
    ) as f:

        db = json.load(f)

    sites = db.get("sites", [])

    if not isinstance(sites, list) or not sites:
        raise RuntimeError("db.json 中没有有效 sites 列表")

    domain_counter = Counter()
    keyword_counter = Counter()

    all_new_domains = set()

    total_success = 0
    total_pages = 0
    total_vod = 0

    failed_sites = []
    site_results = []
    all_errors = []

    print(f"\n接口数量: {len(sites)}")
    print(f"最大分页: {MAX_PAGES}\n")

    # ------------------------------------------------------
    # API 采集
    # ------------------------------------------------------

    for index, site in enumerate(sites, 1):

        if not isinstance(site, dict):
            continue

        api = str(site.get("api", "")).strip()
        name = str(site.get("name", "未命名"))[:30]

        print(
            f"[{index:03d}/{len(sites):03d}] "
            f"{name:<18}",
            end=""
        )

        if not validate_api_url(api):

            print(" ⏩ 无效接口")
            failed_sites.append(name)
            invalid_error = {
                "site": name,
                "page": None,
                "url": safe_request_url(api),
                "http_status": None,
                "exception": "InvalidAPIURL",
                "error": "API 地址格式无效",
                "retry_count": 0,
                "response_preview": ""
            }
            all_errors.append(invalid_error)
            site_results.append({
                "name": name,
                "status": "failed",
                "errors": [invalid_error]
            })
            continue

        ok, domains, vod_count, pages, site_errors = fetch_domains(
            api,
            domain_counter,
            keyword_counter,
            name
        )

        all_errors.extend(site_errors)

        if ok:

            total_success += 1
            total_pages += pages
            total_vod += vod_count

            all_new_domains.update(domains)

            result_icon = " ⚠️ 部分成功" if site_errors else " ✅"
            print(
                f"{result_icon} {pages}页"
                f" | {vod_count}条记录"
                f" | {len(domains)}个域名"
            )

            site_results.append({
                "name": name,
                "pages": pages,
                "vod_records": vod_count,
                "domains": len(domains),
                "status": "partial" if site_errors else "success",
                "errors": site_errors
            })

        else:

            print(" ❌ 采集失败")
            failed_sites.append(name)

            site_results.append({
                "name": name,
                "status": "failed",
                "pages": pages,
                "vod_records": vod_count,
                "domains": len(domains),
                "errors": site_errors
            })

        time.sleep(random.uniform(*SITE_DELAY))

    # ------------------------------------------------------
    # 采集结果检查
    # ------------------------------------------------------

    print("\n" + "-" * 58)

    print(f"成功接口: {total_success}/{len(sites)}")
    print(f"成功页数: {total_pages}")
    print(f"影视记录: {total_vod}")
    print(f"发现域名: {len(all_new_domains)}")
    print(f"动态关键词: {len(keyword_counter)}")

    # 全部失败时不覆盖历史规则
    if total_success == 0:

        raise RuntimeError(
            "全部 API 采集失败，已保护原有规则文件"
        )

    # ------------------------------------------------------
    # 新旧规则合并
    # ------------------------------------------------------

    new_rules = generate_new_rules(
        all_new_domains,
        keyword_counter
    )

    final_rules = old_rules | new_rules

    content = generate_yaml(final_rules)

    # ------------------------------------------------------
    # 先生成临时文件，再安全替换
    # ------------------------------------------------------

    atomic_write(OUTPUT_FILE, content)

    # ------------------------------------------------------
    # 报告
    # ------------------------------------------------------

    rule_stats = Counter(
        rule[0] for rule in new_rules
    )

    report = {
        "version": "2.0",
        "generated_at": time.strftime(
            "%Y-%m-%d %H:%M:%S UTC",
            time.gmtime()
        ),
        "statistics": {
            "total_sites": len(sites),
            "successful_sites": total_success,
            "failed_sites": len(failed_sites),
            "successful_pages": total_pages,
            "vod_records": total_vod,
            "discovered_domains": len(all_new_domains),
            "discovered_keywords": len(keyword_counter),
            "new_domain_rules": len(new_rules),
            "new_exact_rules": rule_stats["DOMAIN"],
            "new_suffix_rules": rule_stats["DOMAIN-SUFFIX"],
            "new_keyword_rules": rule_stats["DOMAIN-KEYWORD"],
            "historical_rules": len(old_rules),
            "final_rules": len(final_rules)
        },
        "failed_sites": failed_sites,
        "top_domains": domain_counter.most_common(100),
        "top_keywords": keyword_counter.most_common(100),
        "sites": site_results
    }

    write_report(report)

    error_report = {
        "version": "1.0",
        "generated_at": time.strftime(
            "%Y-%m-%d %H:%M:%S UTC",
            time.gmtime()
        ),
        "summary": {
            "total_errors": len(all_errors),
            "failed_sites": len(failed_sites),
            "retry_policy": "urllib3 Retry: total=3, connect=3, read=2; status 429/500/502/503/504"
        },
        "errors": all_errors
    }

    atomic_write(
        ERROR_REPORT_FILE,
        json.dumps(error_report, ensure_ascii=False, indent=2)
    )

    # ------------------------------------------------------
    # 最终统计
    # ------------------------------------------------------

    print("\n" + "=" * 58)
    print("          MyVideo v2.0 更新完成")
    print("=" * 58)

    print(f"历史规则: {len(old_rules)}")
    print(f"新增规则: {len(new_rules)}")
    print(f"最终规则: {len(final_rules)}")
    print(f"精确规则: {rule_stats['DOMAIN']}")
    print(f"后缀规则: {rule_stats['DOMAIN-SUFFIX']}")
    print(f"关键词规则: {rule_stats['DOMAIN-KEYWORD']}")

    print("\n输出文件:")
    print("MyVideo.yml")
    print("MyVideo_report.json")
    print("MyVideo_error_report.json")
    print(f"诊断错误数: {len(all_errors)}")

    print("\n✅ 采集任务成功")


if __name__ == "__main__":
    generate()
