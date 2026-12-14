"""
Audit trail. Written in the same transaction as the change it describes, so
the log can never claim something happened that was rolled back (or miss
something that wasn't).
"""

import json
from typing import Any, Dict, Optional


async def record(cur, ctx, action: str, *, target_type: Optional[str] = None,
                 target_id: Optional[str] = None, target_label: Optional[str] = None,
                 metadata: Optional[Dict[str, Any]] = None) -> None:
    p = ctx.principal
    await cur.execute(
        """INSERT INTO docrhino.audit_logs
             (workspace_id, actor_id, actor_type, actor_label, action,
              target_type, target_id, target_label, metadata, ip)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (ctx.workspace_id, p.id, p.kind, p.label, action, target_type,
         None if target_id is None else str(target_id), target_label,
         json.dumps(metadata or {}), ctx.ip))
