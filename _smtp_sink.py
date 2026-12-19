"""Minimal SMTP sink for E2E tests: accepts mail and saves the last message."""
import socketserver
import os

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_last_mail.eml")


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.wfile.write(b"220 sink ESMTP ready\r\n")
        while True:
            line = self.rfile.readline()
            if not line:
                break
            cmd = line.decode("utf-8", "replace").strip()
            u = cmd.upper()
            if u.startswith("EHLO") or u.startswith("HELO"):
                # deliberately no STARTTLS advertised — client falls back to plain
                self.wfile.write(b"250 sink\r\n")
            elif u.startswith("MAIL FROM") or u.startswith("RCPT TO"):
                self.wfile.write(b"250 OK\r\n")
            elif u == "DATA":
                self.wfile.write(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                data = b""
                while True:
                    l = self.rfile.readline()
                    if not l:
                        break
                    if l in (b".\r\n", b".\n"):
                        break
                    data += l
                with open(OUT, "wb") as f:
                    f.write(data)
                self.wfile.write(b"250 OK queued\r\n")
            elif u.startswith("QUIT"):
                self.wfile.write(b"221 bye\r\n")
                break
            else:
                self.wfile.write(b"250 OK\r\n")


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True


if __name__ == "__main__":
    Server(("127.0.0.1", 2625), Handler).serve_forever()
