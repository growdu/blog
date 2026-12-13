"""平台无关内容域（详设 §3.1 的 ``content/``）。

- ``model``：DocumentRecord 等平台无关模型（详设 §4.1）；
- ``discover``：文档发现与固有事实（详设 §5.2）。

组织（organization）/关系（relations）属 PR-4，随后逐模块并入。
"""

from blog_builder.content.discover import doc_slug, scan_content
from blog_builder.content.model import DocumentRecord, EditHistory

__all__ = ["DocumentRecord", "EditHistory", "doc_slug", "scan_content"]
