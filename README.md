# PS5 Pro 补货提醒（只提醒，不登录、不下单）

同时盯 **Amazon 自营** 和 **PlayStation Direct**。

每 8 到 15 秒（随机）不登录地打开一次 Amazon 商品页。**有货 + Amazon.com 自营 + 价格不超过上限** 时，用 Pushover 紧急提醒推到手机：一直响，每 30 秒重复一次，你点确认才停（最多 15 分钟）。

## 安装（Ubuntu / Debian VPS）

```bash
git clone https://github.com/Jsz0802/ps5-restock-alert.git
cd ps5-restock-alert
sudo bash setup.sh            # 装 Python、依赖、.env、systemd 服务（root 登录就直接 bash setup.sh）
nano .env                     # 填 PUSHOVER_USER 和 PUSHOVER_TOKEN
.venv/bin/python ps5_alert.py --test-alert   # 手机应该响一次（加 --emergency 测试重复响铃，点 Acknowledge 停）
.venv/bin/python ps5_alert.py --once         # 查一次页面，看库存/价格/卖家对不对
sudo systemctl restart ps5-alert             # 开始常驻运行
```

如果仓库设成私有，clone 时要用你的 GitHub 账号登录（用户名 + Personal Access Token，或配好 SSH key 后用 `git@github.com:Jsz0802/ps5-restock-alert.git`）。你的 Pushover key 只写在 .env 里，.env 不会进仓库。

## Pushover 两个 key 在哪
- **PUSHOVER_USER：** pushover.net 登录后首页的 User Key。
- **PUSHOVER_TOKEN：** 在 pushover.net 点 "Create an Application/API Token"，名字随便写，拿到的 API Token。
- iPhone：Pushover App 设置里打开 **Critical Alerts**，静音时紧急提醒也会响。

## 日常

```bash
.venv/bin/python ps5_alert.py --log 10        # 最近 10 次检查：时间、是否被拦、有没有货、价格、卖家、有没有发提醒
.venv/bin/python ps5_alert.py --log 50 --all  # 最近 50 行全部日志
journalctl -u ps5-alert -f          # 实时日志
sudo systemctl status ps5-alert     # 是否在跑
sudo systemctl stop ps5-alert       # 停
sudo systemctl restart ps5-alert    # 改完 .env 后生效
sudo systemctl disable --now ps5-alert   # 停掉并不再开机自启
```

更新代码：`git pull && sudo systemctl restart ps5-alert`

日志文件在 `logs/checks.log`（每个 2 MB，自动轮换，保留 5 个旧的）。

## PlayStation Direct
- 每 20 秒左右查一次 PS Direct 的库存接口（就是商品页自己用来显示“有货/没货”的那个），有货时发紧急提醒。
- PS Direct 开排队页（waiting room）通常意味着要补货，也会发紧急提醒。
- 只看 PS5 Pro 2TB（PS Direct 编号 1000050805）。接口也会返回同页的配件，脚本会忽略它们。`--dump psd` 能看到接口返回的原文。
- 排队提醒只在真的被转到排队页时才发（看最终网址和页面标题），普通商品页里的排队脚本不算。
- PS Direct 下单需要登录 PSN，脚本不会登录，提醒后你自己去买。
- PS Direct 防机器人比 Amazon 更严，VPS 上可能读不到；读不到时日志会写 `PSD blocked` 或 `PSD http_403`，连续 20 分钟读不到会发一条普通提醒。不想要可以在 .env 里设 `PSD_ENABLE=0`。

## 要知道的
- **VPS 更容易被 Amazon 拦：** 机房 IP 比家里网络更常碰到验证码。遇到时自动退到 45 到 90 秒再试；连续 20 分钟看不到页面会发一条普通提醒。这时可以把仓库 clone 到家里的 Mac 上，直接跑 `python3 ps5_alert.py`。
- **商品编号要核对：** 默认 B0FTMY4YZ2 没在这边打开核实过。Amazon 上 PS5 Pro 有两个版本，可以都写进 ASINS（逗号隔开）。
- **页面解析没在真实页面上测过：** 按 Amazon 常见的几种页面写的（有货文字、加入购物车按钮、Sold by Amazon.com、Amazon 自营卖家 ID）。拿不准时发“可能有货”的普通提醒，宁可多响也不漏。第一次务必跑 `--once` 看一眼。调试可以把页面存成 HTML，跑 `--parse 文件名`。
- **条款：** Amazon 条款严格说不允许抓页面，但只看一个页面、不登录、不下单，风险很低，最多 IP 被暂时挡，不影响账号。
