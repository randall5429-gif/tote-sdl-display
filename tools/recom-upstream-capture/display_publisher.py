"""Bounded, best-effort local display tee. It never blocks TCP forwarding."""
from collections import deque, OrderedDict
from datetime import datetime, timedelta, timezone
import socket
import threading

from upstream_wire import FrameStream, pack_frame

KL = timezone(timedelta(hours=8))


class DisplayPublisher:
    def __init__(self, destination, queue_bytes=4*1024**2, queue_records=2048):
        self.destination = destination
        self.queue_bytes, self.queue_records = queue_bytes, queue_records
        self.items = deque()
        self.pending = 0
        self.cv = threading.Condition()
        self.stopping = False
        self.dropped = self.sent = self.errors = self.stream_gaps = 0
        self.last_error = None
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.socket.setblocking(False)
        self.thread = threading.Thread(target=self._run, name="local-display-tee", daemon=True)
        self.thread.start()

    def offer(self, session, offset, raw):
        # Called only AFTER successful TCP sendall. No framing, disk, socket
        # send or decoder runs in the old VGS forwarding path.
        stamp = datetime.now(KL).timestamp()
        with self.cv:
            if self.stopping or self.pending + len(raw) > self.queue_bytes or len(self.items) >= self.queue_records:
                self.dropped += 1
                return False
            self.items.append((session, offset, raw, stamp))
            self.pending += len(raw)
            self.cv.notify()
            return True

    def _run(self):
        streams = OrderedDict()
        while True:
            with self.cv:
                while not self.items and not self.stopping:
                    self.cv.wait()
                if not self.items:
                    return
                session, offset, raw, stamp = self.items.popleft()
                self.pending -= len(raw)
            stream, sequence, pending_gap = streams.setdefault(session, (FrameStream(), 0, False))
            streams.move_to_end(session)
            while len(streams) > 32:
                streams.popitem(last=False)
            before = stream.gaps, stream.discarded
            frames = stream.feed(raw, offset)
            recovered = before != (stream.gaps, stream.discarded)
            gap = pending_gap or recovered
            if recovered:
                self.stream_gaps += 1
            for frame in frames:
                sequence += 1
                try:
                    packet = pack_frame(session, sequence, stamp, frame, gap)
                    self.socket.sendto(packet, self.destination)
                    self.sent += 1
                    gap = False
                except (OSError, ValueError) as exc:
                    self.errors += 1
                    self.last_error = str(exc)
                    gap = True
            streams[session] = stream, sequence, gap

    def status(self):
        with self.cv:
            return dict(destination=list(self.destination), sent_frames=self.sent,
                        pending_bytes=self.pending, pending_records=len(self.items),
                        dropped_chunks=self.dropped, send_errors=self.errors,
                        stream_gaps=self.stream_gaps, last_error=self.last_error)

    def close(self):
        with self.cv:
            self.stopping = True
            self.cv.notify_all()
        self.thread.join(2)
        self.socket.close()
