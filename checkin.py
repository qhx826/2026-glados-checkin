#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
2026 GLaDOS 自动签到 (积分增强版)

功能：
- 全自动签到（新版 challenge/proof 协议，2026-11-07 官方调整后必需）
- 精准获取当前积分 (Points)
- PushPlus 微信推送（包含积分、剩余天数、签到结果）
- 智能多域名切换 (优先 glados.cloud)
- 支持 Cookie-Editor 导出格式

新协议流程：
  1) GET /api/user/checkin/challenge -> { code:0, nonce, ttl }
  2) 等待 >= 2500ms（前端强制的人类反应时间下限，<=5s 为 excellent 档）
  3) POST /api/user/checkin body: { token:<hostname>, nonce, proof }
     proof = SHA256_HEX(nonce + "." + "glados-observe-v1")
  缺 nonce/proof 的裸请求服务端仍返回 code:0，但只给 Base 档保底积分。

2026-12-03 改动：请求改走 curl（Cloudflare 会掐 GitHub runner 上 Python
requests/urllib 的连接，curl 不受影响；glados_check.py 同款做法），
签到失败自动重试 3 次（间隔 60s），每次失败打印 HTTP 状态码和返回片段。
"""

import subprocess
import json
import os
import sys
import time
import re
import random
import hashlib
from datetime import datetime

# Fix Windows Unicode Output
if sys.platform.startswith('win'):
    sys.stdout.reconfigure(encoding='utf-8')

# ================= 配置 =================

# 域名优先级：Cloud 第一
DOMAINS = [
    "https://glados.cloud",
    "https://glados.rocks", 
    "https://glados.network",
]

# UA：可用 GLADOS_UA 环境变量覆盖为登录浏览器的真实 UA
# （服务端会做设备校验，UA 与登录设备不一致会返回 code=4 device-mismatch）
UA = os.environ.get('GLADOS_UA', '').strip() or 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36'

def _chrome_major(ua):
    m = re.search(r'Chrome/(\d+)', ua or '')
    return m.group(1) if m else '141'

_CHROME_MAJOR = _chrome_major(UA)

HEADERS = {
    'User-Agent': UA,
    'Content-Type': 'application/json;charset=UTF-8',
    'Accept': 'application/json, text/plain, */*',
    'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
    'sec-ch-ua': f'"Chromium";v="{_CHROME_MAJOR}", "Not=A?Brand";v="24", "Google Chrome";v="{_CHROME_MAJOR}"',
    'sec-ch-ua-mobile': '?0',
    'sec-ch-ua-platform': '"Windows"',
    'sec-fetch-dest': 'empty',
    'sec-fetch-mode': 'cors',
    'sec-fetch-site': 'same-origin',
}

PROOF_SALT = 'glados-observe-v1'

# 2026-12-03：CF 掐 runner 的 Python 连接是间歇性的，单次失败不再直接判死刑
MAX_ATTEMPTS = 3      # 每次签到最多尝试次数
RETRY_DELAY = 60      # 两次尝试之间等待秒数

# ================= 工具函数 =================

def log(msg):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}")

def extract_cookie(raw: str):
    """提取 Cookie，支持 Cookie-Editor 冒号格式"""
    if not raw: return None
    raw = raw.strip()
    
    # Cookie-Editor 格式 (koa:sess=xxx; koa:sess.sig=yyy)
    if 'koa:sess=' in raw or 'koa:sess.sig=' in raw:
        return raw
        
    # JSON
    if raw.startswith('{'):
        try:
            return 'koa.sess=' + json.loads(raw).get('token')
        except: pass
        
    # JWT Token
    if raw.count('.') == 2 and '=' not in raw and len(raw) > 50:
        return 'koa:sess=' + raw
        
    # Standard (gld:sess=...; gld:sess.sig=...; gld:accts=...; gld:accts.sig=...)
    return raw

def get_cookies():
    raw = os.environ.get("GLADOS_COOKIE", "")
    if not raw:
        log("❌ 未配置 GLADOS_COOKIE")
        return []
    
    # Split by enter or &
    sep = '\n' if '\n' in raw else '&'
    return [extract_cookie(c) for c in raw.split(sep) if c.strip()]

# ================= 核心逻辑 =================

class GLaDOS:
    def __init__(self, cookie):
        self.cookie = cookie
        self.domain = DOMAINS[0]
        self.email = "?"
        self.left_days = "?"
        self.points = "?"
        self.points_change = "?"
        self.exchange_info = ""
        self.plan = "?"
        
    def req_domain(self, domain, method, path, data=None):
        """向指定域名发一次请求（走 curl：CF 会掐 Python 的连接，curl 不受影响）"""
        url = f"{domain}{path}"
        cmd = ["curl", "-s", "-w", "\n%{http_code}", "--max-time", "15",
               "--retry", "1", "--retry-delay", "5"]
        for k, v in HEADERS.items():
            cmd += ["-H", f"{k}: {v}"]
        cmd += ["-H", f"Cookie: {self.cookie}",
                "-H", f"Origin: {domain}",
                "-H", f"Referer: {domain}/console/checkin"]
        if method == 'POST':
            cmd += ["-X", "POST", "-d", json.dumps(data or {})]
        cmd.append(url)
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        except Exception as e:
            log(f"⚠️ {domain} curl 执行失败: {e}")
            return None
        if r.returncode != 0:
            log(f"⚠️ {domain} curl 退出码 {r.returncode}，stderr: {(r.stderr or '').strip()[:200]}")
            return None
        parts = (r.stdout or "").rsplit("\n", 1)
        body = parts[0] if len(parts) == 2 else (r.stdout or "")
        try:
            status = int(parts[1].strip()) if len(parts) == 2 else 0
        except ValueError:
            status = 0
        if status != 200:
            log(f"⚠️ {domain} HTTP {status}，返回片段: {body[:200]}")
            return None
        try:
            return json.loads(body)
        except Exception as e:
            log(f"⚠️ {domain} 返回不是 JSON ({e})，片段: {body[:200]}")
            return None

    def req(self, method, path, data=None):
        """带自动域名切换的请求"""
        for d in DOMAINS:
            res = self.req_domain(d, method, path, data)
            if res is not None:
                self.domain = d # Remember working domain
                return res
        return None

    def get_status(self):
        """获取状态：天数、邮箱"""
        res = self.req('GET', '/api/user/status')
        if res and 'data' in res:
            d = res['data']
            self.email = d.get('email', 'Unknown')
            self.left_days = str(d.get('leftDays', '?')).split('.')[0]
            return True
        return False

    def get_points(self):
        """获取积分、变化历史、兑换计划"""
        res = self.req('GET', '/api/user/points')
        if res and 'points' in res:
            # 当前积分
            self.points = str(res.get('points', '0')).split('.')[0]
            
            # 最近一次积分变化
            history = res.get('history', [])
            if history:
                last = history[0]
                change = str(last.get('change', '0')).split('.')[0]
                if not change.startswith('-'):
                    change = '+' + change
                self.points_change = change
            
            # 兑换计划
            plans = res.get('plans', {})
            pts = int(self.points)
            exchange_lines = []
            for plan_id, plan_data in plans.items():
                need = plan_data['points']
                days = plan_data['days']
                if pts >= need:
                    exchange_lines.append(f"✅ {need}分→{days}天 (可兑换)")
                else:
                    exchange_lines.append(f"❌ {need}分→{days}天 (差{need-pts}分)")
            self.exchange_info = "<br>".join(exchange_lines)
            return True
        return False

    def checkin(self):
        """执行签到（新版 challenge/proof 协议）"""
        # 1. 取挑战
        ch = self.req('GET', '/api/user/checkin/challenge')
        if ch and ch.get('code') == 0 and ch.get('nonce'):
            if ch.get('turnstile'):
                log("ℹ️ 挑战接口带 turnstile 字段（服务端可能对可疑 IP 加验证）")
            nonce = str(ch['nonce'])
            domain = self.domain  # 挑战成功的域名，签到必须同域
            host = domain.replace('https://', '').replace('http://', '')
            # 2. 等待人类反应时间（前端下限 2500ms，excellent 档 <=5s）
            wait = 2.8 + random.random() * 1.7
            log(f"挑战已获取，等待 {wait:.1f}s 后提交")
            time.sleep(wait)
            # 3. 计算 proof 并提交
            proof = hashlib.sha256(f"{nonce}.{PROOF_SALT}".encode('utf-8')).hexdigest()
            return self.req_domain(domain, 'POST', '/api/user/checkin', {'token': host, 'nonce': nonce, 'proof': proof})
        log("⚠️ 挑战接口未返回 nonce，改用旧协议裸签（只能拿保底分）")
        return self.req('POST', '/api/user/checkin', {'token': 'glados.cloud'})

# ================= 主程序 =================

def pushplus(token, title, content):
    if not token: return
    try:
        import urllib.parse
        qs = urllib.parse.urlencode({'token': token, 'title': title, 'content': content, 'template': 'html'})
        r = subprocess.run(["curl", "-s", "--max-time", "10",
                            f"http://www.pushplus.plus/send?{qs}"],
                           capture_output=True, text=True, timeout=15)
        if r.returncode == 0:
            log("✅ PushPlus 推送成功")
        else:
            log("❌ PushPlus 推送失败")
    except Exception:
        log("❌ PushPlus 推送失败")

def main():
    log("🚀 2026 GLaDOS Checkin Starting...")
    cookies = get_cookies()
    if not cookies: sys.exit(1)
    
    results = []
    success_cnt = 0
    real_failure = False

    for i, cookie in enumerate(cookies, 1):
        g = GLaDOS(cookie)
        
        # 1. Checkin（失败自动重试：CF 掐连接是间歇性的，换个时间点常能过）
        res = None
        msg = "Network Error"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            res = g.checkin()
            msg = res.get('message', 'Failure') if res else "Network Error"
            if res and ("Checkin" in msg or "logged" in msg.lower() or "already" in msg.lower()):
                break
            if attempt < MAX_ATTEMPTS:
                log(f"第 {attempt} 次签到未果（{msg}），{RETRY_DELAY}s 后重试")
                time.sleep(RETRY_DELAY)
        if res and res.get('code') == 4:
            log("❌ 设备校验不通过（device-mismatch）：脚本 UA 与登录浏览器不一致，需把 GLADOS_UA 换成登录浏览器的 UA")
        
        # 2. Get Info (Refresh data)
        g.get_status()
        g.get_points()
        
        # 3. Log
        status_icon = "✅" if "Checkin" in msg else "⚠️"
        log(f"用户: {g.email} | 积分: {g.points} | 天数: {g.left_days} | 结果: {msg}")
        
        if "Checkin" in msg:
            success_cnt += 1
        elif "logged" not in msg.lower() and "already" not in msg.lower():
            # 既没签上、也不是“今天已签过”：是真的失败了
            real_failure = True
        
        # 4. Result Formatting
        results.append(f"""
<div style="border:2px solid #333; padding:15px; margin-bottom:15px; border-radius:10px; background:#fff;">
    <h3 style="margin:0 0 15px 0; color:#333; border-bottom:2px solid #333; padding-bottom:8px;">👤 {g.email}</h3>
    <p style="margin:8px 0; color:#000; font-size:16px;"><b>当前积分:</b> <span style="color:#e74c3c; font-size:22px; font-weight:bold;">{g.points}</span> <span style="color:#27ae60; font-weight:bold;">({g.points_change})</span></p>
    <p style="margin:8px 0; color:#000; font-size:16px;"><b>剩余天数:</b> <span style="font-weight:bold;">{g.left_days} 天</span></p>
    <p style="margin:8px 0; color:#000; font-size:16px;"><b>签到结果:</b> {msg}</p>
    <div style="margin-top:15px; padding:12px; background:#f0f0f0; border-radius:8px; border:1px solid #ccc;">
        <p style="margin:0 0 8px 0; color:#333; font-weight:bold; font-size:15px;">🎁 兑换选项:</p>
        <p style="margin:0; color:#000; font-size:14px; line-height:1.8;">{g.exchange_info}</p>
    </div>
</div>
""")

    # Push
    ptoken = os.environ.get("PUSHPLUS_TOKEN")
    if ptoken:
        # Get first user's points for title
        first_points = "多账户"
        if len(cookies) == 1:
            # Re-parse log to find points? Or just use last object
            # Ideally store objects. Using simplified approach:
            pass 
        
        title = f"GLaDOS签到: 成功{success_cnt}/{len(cookies)}"
        content = "".join(results)
        content += f"<br><small>时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</small>"
        pushplus(ptoken, title, content)

    # 失败要大声说出来：让 workflow 的 Retry on Failure 步骤触发，
    # 失败也从 Actions 列表上看得见，不再静默“成功”
    if real_failure:
        log("❌ 本次签到未完成（既没签上、也不是已签过），退出码 1 触发 workflow 重试")
        sys.exit(1)

if __name__ == '__main__':
    main()
