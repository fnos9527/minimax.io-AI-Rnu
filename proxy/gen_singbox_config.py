"""
把 VLESS 分享链接 (NODE_LINK) 转换成 sing-box 配置文件。

支持的传输方式（对应 Xray 里的 xxxSettings）：
  type=tcp / raw     -> tcpSettings   (sing-box: 不设置 transport)
  type=ws            -> wsSettings    (sing-box: transport.type = ws，支持 ?ed= 早期数据)
  type=grpc          -> grpcSettings  (sing-box: transport.type = grpc)
  type=http / h2     -> httpSettings  (sing-box: transport.type = http)
  type=httpupgrade   -> httpupgradeSettings (sing-box: transport.type = httpupgrade)

支持的安全层：none / tls / reality（含 flow=xtls-rprx-vision、fp 指纹、alpn、allowInsecure）。

NODE_LINK 兼容的格式：
  1. 单条 vless://... 链接
  2. 多行文本（取第一条 vless://）
  3. 整段 base64 编码的订阅内容（自动解码后取第一条 vless://）

用法：
  NODE_LINK='vless://...' python gen_singbox_config.py <输出路径> [socks端口]
"""
import base64
import binascii
import json
import os
import sys
from urllib.parse import urlsplit, parse_qs, unquote


def log(msg):
    # 只输出到 stderr，且绝不打印 uuid / 服务器地址等敏感信息
    print(msg, file=sys.stderr)


def try_b64decode(text):
    s = text.strip().replace("\n", "").replace("\r", "")
    s += "=" * (-len(s) % 4)
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            return decoder(s).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            continue
    return None


def pick_vless_link(raw):
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("NODE_LINK 为空")

    candidates = [raw]
    if "vless://" not in raw:
        decoded = try_b64decode(raw)
        if decoded:
            candidates.append(decoded)

    for text in candidates:
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("vless://"):
                return line
    raise ValueError("NODE_LINK 中没有找到 vless:// 链接（目前只支持 VLESS 协议）")


def q(params, *names, default=""):
    """按多个候选参数名取值（兼容不同客户端导出的写法）"""
    for n in names:
        v = params.get(n)
        if v and v[0] != "":
            return unquote(v[0]).strip()
    return default


def parse_vless(link):
    u = urlsplit(link)
    if not u.username or not u.hostname or not u.port:
        raise ValueError("VLESS 链接格式不正确，应为 vless://uuid@host:port?参数#备注")

    params = parse_qs(u.query, keep_blank_values=True)
    return {
        "uuid": unquote(u.username),
        "server": u.hostname,  # urlsplit 会自动去掉 IPv6 的 []
        "port": int(u.port),
        "name": unquote(u.fragment or ""),
        "params": params,
    }


def build_tls(params, server):
    security = q(params, "security", default="none").lower()
    if security in ("", "none"):
        return None, security

    if security not in ("tls", "reality", "xtls"):
        raise ValueError(f"不支持的 security 类型: {security}")

    sni = q(params, "sni", "peer", "serverName") or q(params, "host").split(",")[0].strip() or server
    tls = {"enabled": True, "server_name": sni}

    if q(params, "allowInsecure", "insecure", "allow_insecure") in ("1", "true", "True"):
        tls["insecure"] = True

    alpn = q(params, "alpn")
    if alpn:
        tls["alpn"] = [a.strip() for a in alpn.split(",") if a.strip()]

    fp = q(params, "fp", "fingerprint")
    if security == "reality":
        pbk = q(params, "pbk", "publicKey", "public_key")
        if not pbk:
            raise ValueError("reality 节点缺少 pbk(public key) 参数")
        tls["reality"] = {"enabled": True, "public_key": pbk, "short_id": q(params, "sid", "shortId", "short_id")}
        # reality 必须开启 uTLS
        fp = fp or "chrome"

    if fp:
        tls["utls"] = {"enabled": True, "fingerprint": fp}

    return tls, security


def build_transport(params, server):
    net = q(params, "type", "net", "network", default="tcp").lower()
    host = q(params, "host")
    path = q(params, "path", default="/") or "/"

    if net in ("tcp", "raw"):
        header_type = q(params, "headerType").lower()
        if header_type == "http":
            log("⚠️ tcpSettings 的 headerType=http 伪装 sing-box 不支持，按普通 tcp 处理")
        return None, "tcpSettings"

    if net == "ws":
        ws = {"type": "ws", "path": path}
        if host:
            ws["headers"] = {"Host": host}
        # 兼容 path 里带 ?ed=2048 的早期数据写法
        if "?ed=" in path:
            real_path, _, ed = path.partition("?ed=")
            ws["path"] = real_path or "/"
            try:
                ws["max_early_data"] = int(ed.split("&")[0])
                ws["early_data_header_name"] = "Sec-WebSocket-Protocol"
            except ValueError:
                pass
        elif q(params, "ed"):
            try:
                ws["max_early_data"] = int(q(params, "ed"))
                ws["early_data_header_name"] = "Sec-WebSocket-Protocol"
            except ValueError:
                pass
        return ws, "wsSettings"

    if net == "grpc":
        service = q(params, "serviceName", "service_name") or (path.strip("/") if path != "/" else "")
        return {"type": "grpc", "service_name": service}, "grpcSettings"

    if net in ("http", "h2"):
        h = {"type": "http", "path": path}
        if host:
            h["host"] = [x.strip() for x in host.split(",") if x.strip()]
        return h, "httpSettings"

    if net == "httpupgrade":
        h = {"type": "httpupgrade", "path": path}
        if host:
            h["host"] = host
        return h, "httpupgradeSettings"

    raise ValueError(f"sing-box 不支持的传输方式: type={net}（xhttp/splithttp/kcp/quic 不支持）")


def build_config(link, socks_port):
    node = parse_vless(link)
    params = node["params"]

    outbound = {
        "type": "vless",
        "tag": "proxy",
        "server": node["server"],
        "server_port": node["port"],
        "uuid": node["uuid"],
        "packet_encoding": "xudp",
    }

    flow = q(params, "flow")
    if flow:
        outbound["flow"] = flow

    tls, security = build_tls(params, node["server"])
    if tls:
        outbound["tls"] = tls

    transport, transport_name = build_transport(params, node["server"])
    if transport:
        outbound["transport"] = transport

    log(f"✅ 已解析节点: 传输={transport_name}, 安全={security}, flow={flow or '无'}")

    return {
        "log": {"level": "warn", "timestamp": True},
        "inbounds": [
            {
                "type": "socks",
                "tag": "socks-in",
                "listen": "127.0.0.1",
                "listen_port": socks_port,
            }
        ],
        "outbounds": [outbound],
    }


def main():
    if len(sys.argv) < 2:
        log("用法: python gen_singbox_config.py <输出路径> [socks端口]")
        sys.exit(2)

    out_path = sys.argv[1]
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 1080

    try:
        link = pick_vless_link(os.environ.get("NODE_LINK", ""))
        config = build_config(link, port)
    except Exception as e:
        log(f"❌ 解析 NODE_LINK 失败: {e}")
        sys.exit(1)

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)
    log(f"✅ sing-box 配置已写入 {out_path}（本地 SOCKS5: 127.0.0.1:{port}）")


if __name__ == "__main__":
    main()
