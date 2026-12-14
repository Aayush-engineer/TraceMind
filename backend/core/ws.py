"""Process-local WebSocket fan-out, shared by main.py, the API routers and the worker."""
import json
import logging

from fastapi import WebSocket

logger = logging.getLogger(__name__)


class ConnectionManager:

    def __init__(self):
        self._connections: dict[str, list[WebSocket]] = {}

    async def connect(self, project_id: str, ws: WebSocket):
        await ws.accept()
        self._connections.setdefault(project_id, []).append(ws)
        logger.info("WS connected: project=%s total=%d",
                    project_id, len(self._connections[project_id]))

    def disconnect(self, project_id: str, ws: WebSocket):
        conns = self._connections.get(project_id, [])
        if ws in conns:
            conns.remove(ws)
        logger.info("WS disconnected: project=%s remaining=%d", project_id, len(conns))

    async def broadcast(self, project_id: str, message: dict):
        conns   = self._connections.get(project_id, [])
        dead    = []
        payload = json.dumps(message, default=str)

        for ws in list(conns):
            try:
                await ws.send_text(payload)
            except Exception:
                dead.append(ws)

        for ws in dead:
            self.disconnect(project_id, ws)

    async def broadcast_all(self, message: dict):
        for project_id in list(self._connections.keys()):
            await self.broadcast(project_id, message)


manager = ConnectionManager()
