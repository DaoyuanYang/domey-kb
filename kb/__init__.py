"""domey 知识库 · 增量整理系统。"""

import uuid

__version__ = "0.1.0"

# unit_id 出生命名空间：固定值，保证冷重建时 uuid5 可复现
KB_NS = uuid.uuid5(uuid.NAMESPACE_URL, "https://domey.local/kb")
