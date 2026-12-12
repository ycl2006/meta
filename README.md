# Meta Video Rules (Internal Use Only)
MyVideo v2.2 自动清理增强版

包含文件：
- MyVideo.py
- requirements.txt
- .github/workflows/update&clean.yml

仓库中必须保留原有 db.json 和 MyVideo.yml；不要用空文件覆盖它们。

自动清理策略：
1. 仅检查 MyVideo.yml 中的 DOMAIN 和 DOMAIN-SUFFIX，不检查 DOMAIN-KEYWORD。
2. 连续 3 次不同 GitHub Actions run 的 DNS 失败，标记 suspected_stale。
3. 连续 5 次不同 GitHub Actions run 的 DNS 失败，自动删除对应规则。
4. 已删除域名继续检测；DNS 恢复后自动恢复原始规则。
5. TCP 不通、HTTP 状态、SSL 错误均不触发删除。
6. 本轮所有资源站 API 采集失败时，不累计失败次数、不删除、不恢复。
7. 本轮 API 重新发现的域名受到保护，不会被本轮清理。
8. 不会删除规则集中的最后一条规则，避免生成空规则集。
9. 当至少检查 5 个域名且本轮 DNS 失败比例达到 50%，触发全局 DNS 异常保护，本轮不累计、不删除、不恢复。
10. 规则变化前备份当前 MyVideo.yml 到 MyVideo.yml.bak。
11. MyVideo_removed.json 记录删除与恢复事件；MyVideo_domain_health.json 保存连续失败计数和待恢复规则。

部署：
1. 先备份仓库里的 MyVideo.py、.github/workflows/update&clean.yml 和 MyVideo.yml。
2. 用本包 MyVideo.py 替换仓库 MyVideo.py。
3. 确保 requirements.txt 内容一致。
4. 用本包 .github/workflows/update&clean.yml 替换仓库同名工作流。
5. 保留 db.json、MyVideo.yml，不要覆盖。
6. 手动运行一次 Actions，确认报告、规则和推送均正常。

注意：DNS 检测基于 GitHub-hosted runner 的解析结果，不代表所有地区网络。首次部署时，旧的 v2.2 健康状态文件会沿用已有 domains 计数；原先没有的 retired_rules 会自动初始化。
