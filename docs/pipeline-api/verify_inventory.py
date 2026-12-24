"""Run the pinned inventory learner check against the pinned attachment files."""

import runpy
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread


def main(lab):
    published = lab / "content" / "modules" / "ROOT" / "attachments"
    learner = runpy.run_path(str(lab / "chart" / "files" / "verify.py"))
    paths = {learner["COMPONENT"] + "_attachments/" + name: published / name for name in learner["FILES"]}

    class Attachments(BaseHTTPRequestHandler):
        def do_GET(self):
            path = paths.get(self.path)
            if path is None or not path.is_file():
                self.send_error(404)
                return
            contents = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Length", str(len(contents)))
            self.end_headers()
            self.wfile.write(contents)

    with ThreadingHTTPServer(("127.0.0.1", 0), Attachments) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                learner["verify"](f"http://127.0.0.1:{server.server_port}", Path(directory))
        finally:
            server.shutdown()
            worker.join()


if __name__ == "__main__":
    main(Path(sys.argv[1]))
