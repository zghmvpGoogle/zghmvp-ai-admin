"""只接收未压缩的 Arrow IPC 流。先检查全部消息和声明的缓冲区，再交给 Polars。"""

import struct


class InvalidStream(ValueError):
    def __init__(self) -> None:
        super().__init__("分析数据流格式或长度无效")


class _Metadata:
    """Arrow Message.fbs 使用小端 FlatBuffers，所有引用必须留在本条元数据内。"""

    def __init__(self, data: memoryview) -> None:
        self.data = data

    def number(self, offset: int, fmt: str = "<I") -> int:
        if offset < 0 or offset + struct.calcsize(fmt) > len(self.data):
            raise InvalidStream
        return int(struct.unpack_from(fmt, self.data, offset)[0])

    def field(self, table: int, index: int) -> int | None:
        vtable = table - self.number(table, "<i")
        slot = 4 + 2 * index
        if slot + 2 > self.number(vtable, "<H"):
            return None
        delta = self.number(vtable + slot, "<H")
        return table + delta if delta else None

    def reference(self, table: int, index: int) -> int:
        at = self.field(table, index)
        if at is None:
            raise InvalidStream
        return at + self.number(at)

    def length(self, table: int, index: int) -> int:
        at = self.field(table, index)
        return self.number(at, "<q") if at is not None else 0

    def columns(self, schema: int) -> int:
        fields = self.reference(schema, 1)
        width = self.number(fields)
        if width > 68:
            raise InvalidStream
        for i in range(width):
            at = fields + 4 + i * 4
            column = at + self.number(at)
            kind = self.field(column, 2)
            # 仅标量。排除字典、嵌套、视图和固定宽度二进制等可放大分配的编码。
            if kind is None or self.number(kind, "B") not in {*range(1, 11), 18, 19, 20}:
                raise InvalidStream
            if self.field(column, 4) is not None:
                raise InvalidStream
        return width

    def batch(self, batch: int, width: int, remaining: int, body: int) -> int:
        # RecordBatch.compression 存在时，无论算法、声明原长和压缩比如何，一律拒绝。
        if self.field(batch, 3) is not None:
            raise InvalidStream
        rows = self.length(batch, 0)
        nodes = self.reference(batch, 1)
        if not 0 <= rows <= remaining or self.number(nodes) != width:
            raise InvalidStream
        for i in range(width):
            at = nodes + 4 + i * 16
            if self.number(at, "<q") != rows or not 0 <= self.number(at + 8, "<q") <= rows:
                raise InvalidStream
        buffers = self.reference(batch, 2)
        count = self.number(buffers)
        if count > width * 3:
            raise InvalidStream
        end = 0
        for i in range(count):
            at = buffers + 4 + i * 16
            offset, length = self.number(at, "<q"), self.number(at + 8, "<q")
            if offset < end or length < 0 or offset + length > body:
                raise InvalidStream
            end = offset + length
        return rows


def check_stream(data: bytes, rows: int) -> int:
    """只允许一条 Schema、若干 RecordBatch 和精确的结束标记，不接受文件尾索引。"""
    offset = total = 0
    width = None
    view = memoryview(data)
    while offset + 8 <= len(data):
        marker, size = struct.unpack_from("<II", data, offset)
        offset += 8
        if marker != 0xFFFFFFFF or size % 8 or size > len(data) - offset:
            raise InvalidStream
        if not size:
            if width is None or offset != len(data):
                raise InvalidStream
            return total
        meta = _Metadata(view[offset : offset + size])
        offset += size
        message = meta.number(0)
        tag = meta.field(message, 1)
        header = meta.reference(message, 2)
        body = meta.length(message, 3)
        if tag is None or not 0 <= body <= len(data) - offset or body % 8:
            raise InvalidStream
        if width is None and meta.number(tag, "B") == 1 and not body:
            width = meta.columns(header)
        elif width is not None and meta.number(tag, "B") == 3:
            total += meta.batch(header, width, rows - total, body)
        else:
            raise InvalidStream
        offset += body
    raise InvalidStream
