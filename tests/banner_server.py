"""Stand-in for an awake desktop's sshd: greet every connection like one, then hang up."""
import socket
import sys

srv = socket.create_server(("127.0.0.1", int(sys.argv[1])), backlog=8)
while True:
    conn, _ = srv.accept()
    conn.sendall(b"SSH-2.0-fake\r\n")
    conn.close()
