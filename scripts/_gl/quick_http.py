"""An HTTP server that starts at once, even where a reverse DNS lookup hangs."""
from __future__ import annotations

import http.server
import socketserver


class QuickHTTPServer(http.server.ThreadingHTTPServer):
    def server_bind(self) -> None:
        # HTTPServer's own server_bind also looks up the address's full name (socket.getfqdn), which only CGI scripts need
        # and which can take over 30 s on a Mac.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = str(self.server_address[0]), self.server_address[1]
