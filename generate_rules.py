import json
import re
import os
import requests
import time
import random
from urllib.parse import urlparse

# =============================
# 📁 生产环境配置
# =============================
BASE_PATH = os.path.dirname(os.path.abspath(__file__))
JSON_DB = os.path.join(BASE_PATH, 'db.json')
OUTPUT_FILE = os.path.join(BASE_PATH, 'MyVideo.yml')

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36',
    'Accept': 'application/json'
}

def get_root_domain(domain):
    """提取根域名，例如 v1.api.m3u8.com -> m3u8.com"""
    if not domain or "." not in domain: return domain
    parts = domain.split('.')
    return ".".join(parts[-2:]) if len(parts) >= 2 else domain

def extract_urls(text):
    """从文本中嗅探 URL"""
    if not text: return set()
    return set(re.findall(r'https?://[^\$,\s\x22\x27]+', text))

def fetch_domains(api_url, domain_counter):
    """从影视站 API 采集域名（多页连续抓取以获取更多地址）"""
    found_domains, found_keywords = set(), set()
    success_pages = 0
    
    # 【核心改动】：不再只随机抓1页，而是主动抓取多页（例如连续抓取 1 到 5 页）
    # 你也可以根据需要把范围改成 range(1, 10) 甚至更多
    target_pages = list(range(1, 6))
    random.shuffle(target_pages) # 打乱顺序，避免给对方服务器造成瞬时规律请求
    
    for page in target_pages:
        fetched_in_page = False
        for attempt in range(1, 3): # 每页给 2 次重试机会
            try:
                target_url = f"{api_url}?ac=detail&pg={page}"
                resp = requests.get(target_url, headers=HEADERS, timeout=10)
                
                if resp.status_code != 200:
                    break # 状态码不对直接跳过这一页
                    
                data = resp.json()
                vod_list = data.get('list', [])
                if not vod_list:
                    # 如果这一页没有数据（说明可能超出总页数），直接跳出当前页循环
                    break 
                    
                for vod in vod_list:
                    urls = extract_urls(f"{vod.get('vod_play_url','')}|{vod.get('vod_play_from','')}")
                    for u in urls:
                        domain = urlparse(u).netloc.split(':')[0].lower()
                        if not domain or "." not in domain: continue
                        root = get_root_domain(domain)
                        
                        # 采集到的新域名权重累加
                        domain_counter[domain] = domain_counter.get(domain, 0) + 1
                        domain_counter[root] = domain_counter.get(root, 0) + 1
                        found_domains.update([domain, root])
                        
                        kw = root.split('.')[0]
                        if len(kw) > 3: found_keywords.add(kw)
                        
                success_pages += 1
                fetched_in_page = True
                time.sleep(random.uniform(0.3, 0.8)) # 稍微停顿，防止请求过快被封
                break
                
            except requests.exceptions.Timeout:
                if attempt == 2: print(f" [P{page}超时]", end="")
            except Exception:
                break
                
        if success_pages >= 3: 
            # 只要成功抓取了 3 页以上的数据，就差不多了，不必把 5 页全搜完以节省时间
            break

    if success_pages > 0:
        return True, found_domains, found_keywords
    else:
        return False, set(), set()

# =============================
# 🚀 主程序
# =============================
def generate():
    print("--- [PROD] 规则更新任务启动 (多页深度采集模式) ---")
    if not os.path.exists(JSON_DB):
        print("❌ 错误: db.json 不存在"); return

    all_domains, domain_counter = set(), {}
    all_keywords = {"m3u8", "cdnlz", "yzzy", "bfzy", "jszy", "360zy", "ffzy", "lzzy"}
    
    count_old, count_new = 0, 0

    # 1. 加载存量规则
    if os.path.exists(OUTPUT_FILE):
        print("📥 正在加载存量规则并锁定权重...")
        try:
            with open(OUTPUT_FILE, 'r', encoding='utf-8') as f:
                content = f.read()
                existing = re.findall(r'DOMAIN(?:-SUFFIX|-KEYWORD)?,\s*([^,\s\n]+)', content)
                for d in existing:
                    d = d.lower().strip()
                    if d not in all_domains:
                        all_domains.add(d)
                        count_old += 1
                    domain_counter[d] = 10 
        except Exception as e:
            print(f"⚠️ 读取旧文件失败: {e}")

    # 2. 采集新数据
    with open(JSON_DB, 'r', encoding='utf-8') as f:
        sites = json.load(f).get('sites', [])

    print(f"📡 正在深度扫描 {len(sites)} 个影视接口...")
    for i, site in enumerate(sites, 1):
        api = site.get('api', '')
        site_name = site.get('name', '未命名')
        print(f"[{i:02d}] 正在处理: {site_name:<10}", end="")
        
        if api.startswith("http"):
            ok, ds, ks = fetch_domains(api, domain_counter)
            if ok:
                new_finds = ds - all_domains
                count_new += len(new_finds)
                all_domains.update(ds)
                all_keywords.update(ks)
                print(f" ✅ 成功扩展 +{len(new_finds)} 域名")
            else:
                print(" ❌ 无法连接或无数据")
        else:
            print(" ⏩ 链接无效(Skip)")

    # 3. 智能过滤（适当放宽门槛，让更多有价值的新域名被收录）
    final_domains = set()
    for d in all_domains:
        # 只要出现过 2 次以上，或者属于根域名，就保留
        if d.count('.') == 1 or domain_counter.get(d, 0) >= 2:
            final_domains.add(d)

    blacklist = {"static", "api", "player", "image", "ts", "index", "script", "css", "js"}
    final_keywords = {k for k in all_keywords if k not in blacklist and len(k) > 3}

    # 4. 写入 YAML
    print(f"📝 写入更新至 {OUTPUT_FILE}...")
    try:
        with open(OUTPUT_FILE, 'w', encoding='utf-8') as f:
            f.write("payload:\n")
            sorted_ds = sorted(list(final_domains))
            
            for d in sorted_ds:
                if d.count('.') >= 2: f.write(f"  - DOMAIN,{d}\n")
            for d in sorted_ds:
                if d.count('.') == 1: f.write(f"  - DOMAIN-SUFFIX,{d}\n")
            for k in sorted(final_keywords):
                f.write(f"  - DOMAIN-KEYWORD,{k}\n")
    except Exception as e:
        print(f"❌ 写入失败: {e}")

    print(f"\n[STATS] 继承:{count_old} | 新获:{count_new} | 最终总数:{len(final_domains)}")
    print("--- 任务圆满完成 ---")

if __name__ == "__main__":
    generate()
