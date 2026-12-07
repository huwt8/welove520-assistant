# certs/ —— 内置根证书包

## 里面是什么

`ca-bundle.pem` = **Mozilla 根证书包**（curl.se 官方分发版，2026-10-29 下载，118 张根证书）。

## 为什么要带这份包

游戏服 `sweet.api.welove520.com` 的证书链信任锚是 `Certum Trusted Network CA`：

```
sweet.api.welove520.com
  ← TrustAsia DV TLS RSA CA 2024
  ← TrustAsia TLS RSA Root CA
  ← Certum Trusted Network CA
```

部分 Windows 机器的「受信任的根证书颁发机构」被精简过（本机只剩 22 张），没有 Certum，
OpenSSL 拼不出完整链，发包直接报：

```
CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate
```

结果不是「某一条通道报错」，而是采集全挂 → 快照不再更新 → 12 条通道集体 hold。

`lover_api.ssl_context()` 用「系统根 + 这份包」合并出的信任库，与具体机器无关，
换一台根库同样残缺的机器也不会复发。

## 更新方法

```bash
curl -fsSL https://curl.se/ca/cacert.pem -o certs/ca-bundle.pem
python -c "import ssl;c=ssl.create_default_context(cafile='certs/ca-bundle.pem');print(len(c.get_ca_certs()))"
```

第二条命令应打印 100 以上。Mozilla 大约每季度更新一次根证书列表。

## 注意

* 这是**资源**不是数据：跟仓库一起走，不按账号分，不进 `data/`（那边会被清理逻辑碰）。
* 包缺失或损坏**不致命**：`ssl_context()` 只告警并退回系统信任库，不会让采集停摆。
* 任何情况下都不要用 `ssl.CERT_NONE` 绕过 —— 请求体里带 `access_token`。
