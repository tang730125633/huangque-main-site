"""Public-voice synthesis from server/content_domains/cosyvoice.py (ccfb0efb)."""
import base64
import hashlib
import json
import os
import socket
import ssl
import struct


class CosyVoiceTaskError(RuntimeError):
    """CosyVoice 合成 task-failed。retryable=True 表示瞬时故障(如 InternalError/530)，可安全重试。"""
    def __init__(self, message, code="", retryable=False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


DASHSCOPE_WS_HOST = "dashscope.aliyuncs.com"
DASHSCOPE_WS_PATH = "/api-ws/v1/inference"

PUBLIC_VOICE_PRESETS = {
    "S_d21F8OR62": "longwan",       # 温柔女声（情感种草）
    "S_l8wE8OR62": "longxiaochun",  # 活力女声（广告推荐）
    "S_pa0E8OR62": "longcheng",     # 沉稳男声（知识口播）
    "S_xaUB8OR62": "longxiaoxia",   # 亲和女声（本地生活）
}


def _ws_connect(api_key, timeout):
    _host = DASHSCOPE_WS_HOST
    raw = socket.create_connection((_host, 443), timeout=timeout)
    sock = ssl.create_default_context().wrap_socket(raw, server_hostname=_host)
    try:
        return sock, _upgrade(sock, api_key, timeout)
    except BaseException:
        sock.close()
        raise


def _upgrade(sock, api_key, timeout):
    sock.settimeout(timeout)
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall((
        "GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
        "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n"
        "Authorization: Bearer %s\r\n\r\n" % (DASHSCOPE_WS_PATH, DASHSCOPE_WS_HOST, key, api_key)
    ).encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise RuntimeError("CosyVoice WebSocket 握手连接关闭")
        buf += chunk
        if len(buf) > 65536:
            raise RuntimeError("CosyVoice handshake too large")
    head, _, leftover = buf.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode("latin1")
    if status_line.split()[1:2] != ["101"]:
        raise RuntimeError("CosyVoice WebSocket 握手失败: " + status_line)
    accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
    if not any(line.partition(":")[0].lower() == "sec-websocket-accept" and line.partition(":")[2].strip() == accept
               for line in head.decode("latin1").split("\r\n")[1:]):
        raise RuntimeError("CosyVoice WebSocket Accept 校验失败")
    return leftover


def _ws_send(sock, data, opcode=0x1):
    fin_op = 0x80 | opcode
    n = len(data)
    if n < 126:
        header = struct.pack("!BB", fin_op, 0x80 | n)
    elif n < 65536:
        header = struct.pack("!BBH", fin_op, 0x80 | 126, n)
    else:
        header = struct.pack("!BBQ", fin_op, 0x80 | 127, n)
    mask = os.urandom(4)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
    sock.sendall(header + mask + masked)


def _ws_frames(sock, leftover):
    buf = leftover

    def fill(n):
        nonlocal buf
        while len(buf) < n:
            chunk = sock.recv(65536)
            if not chunk:
                raise ConnectionError("CosyVoice WebSocket 连接关闭")
            buf += chunk

    partial = bytearray()
    data_opcode = None
    while True:
        fill(2)
        final = bool(buf[0] & 0x80)
        if buf[0] & 0x70 or buf[1] & 0x80:
            raise RuntimeError("Unexpected CosyVoice frame flags")
        opcode = buf[0] & 0x0F
        ln = buf[1] & 0x7F
        idx = 2
        if ln == 126:
            fill(4)
            ln = struct.unpack("!H", buf[2:4])[0]
            idx = 4
        elif ln == 127:
            fill(10)
            ln = struct.unpack("!Q", buf[2:10])[0]
            idx = 10
        if ln > 16 * 1024 * 1024:
            raise RuntimeError("CosyVoice frame too large")
        fill(idx + ln)
        payload = buf[idx:idx + ln]
        buf = buf[idx + ln:]
        if opcode >= 8:
            if not final or ln > 125:
                raise RuntimeError("Invalid CosyVoice control frame")
            if opcode == 9:
                _ws_send(sock, payload, opcode=10)
            elif opcode == 8:
                yield opcode, payload
                return
            continue
        if opcode in (1, 2) and data_opcode is None:
            data_opcode = opcode
        elif opcode != 0 or data_opcode is None:
            raise RuntimeError("Invalid CosyVoice continuation")
        if len(partial) + len(payload) > 16 * 1024 * 1024:
            raise RuntimeError("CosyVoice message too large")
        partial.extend(payload)
        if final:
            yield data_opcode, bytes(partial)
            data_opcode = None
            partial.clear()


def synth(voice, text, api_key, rate, pitch, volume):
    model = "cosyvoice-v1"
    fmt, sample_rate = "mp3", 22050
    params = {"voice": voice, "format": fmt, "sample_rate": sample_rate,
              "rate": max(0.5, min(2.0, float(rate))),
              "pitch": max(0.5, min(2.0, float(pitch))),
              "volume": max(0, min(100, int(volume)))}
    sock, leftover = _ws_connect(api_key, 60)
    try:
        task_id = os.urandom(16).hex()
        _ws_send(sock, json.dumps({
            "header": {"action": "run-task", "task_id": task_id, "streaming": "duplex"},
            "payload": {"model": model, "task_group": "audio", "task": "tts",
                        "function": "SpeechSynthesizer", "input": {}, "parameters": params},
        }).encode())
        frames = _ws_frames(sock, leftover)
        for op, pl in frames:
            if op == 0x1:
                event = json.loads(pl)["header"]["event"]
                if event == "task-started":
                    break
                if event == "task-failed":
                    raise RuntimeError("CosyVoice rejected synthesis")
            if op == 0x8:
                raise RuntimeError("CosyVoice 合成未启动即关闭")
        _ws_send(sock, json.dumps({
            "header": {"action": "continue-task", "task_id": task_id, "streaming": "duplex"},
            "payload": {"input": {"text": text}}}).encode())
        _ws_send(sock, json.dumps({
            "header": {"action": "finish-task", "task_id": task_id, "streaming": "duplex"},
            "payload": {"input": {}}}).encode())
        audio = bytearray()
        for op, pl in frames:
            if op == 0x2:                    # binary = 音频块
                audio += pl
                if len(audio) > 32 * 1024 * 1024:
                    raise RuntimeError("CosyVoice audio too large")
            elif op == 0x1:
                ev = json.loads(pl)
                event = ev["header"]["event"]
                if event == "task-finished":
                    break
                if event == "task-failed":
                    header = ev.get("header") or {}
                    error_code = str(header.get("error_code") or "")
                    # 瞬时故障（530/InternalError 等）可重试；其余（如内容审核）不可重试
                    retryable = error_code in ("InternalError", "530", "TransientError")
                    raise CosyVoiceTaskError(
                        "CosyVoice 合成失败: " + json.dumps(header, ensure_ascii=False)[:200],
                        code=error_code, retryable=retryable)
            elif op == 0x8:
                raise RuntimeError("CosyVoice closed before task-finished")
        if not audio:
            raise RuntimeError("CosyVoice 合成返回为空")
        return bytes(audio)
    finally:
        try:
            sock.close()
        except Exception:
            pass
