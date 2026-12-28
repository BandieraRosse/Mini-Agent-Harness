"""Bounded command log navigation. Offsets refer to redacted UTF-8 bytes."""


def utf8_start(segment, index):
    while 0 < index < len(segment) and segment[index] & 0xC0 == 0x80:
        index -= 1
    return index


def find_retained(job, needle, offset):
    # Never join bytes from opposite sides of a discarded range.
    for base, segment in ((0, job.output), (job.total_bytes - len(job.tail), job.tail)):
        index = segment.find(needle, max(0, offset - base))
        if index >= 0:
            return base + index
    return None


def page_budget(output_mode, max_output_bytes, *, tail_preview, incremental, ok):
    if not tail_preview:
        return max_output_bytes
    return max_output_bytes // (4 if not ok and (output_mode == 'head_tail' or incremental) else 2)


def needs_tail_preview(job, output_mode, offset, max_output_bytes, *, incremental, complete, ok):
    remaining = job.total_bytes - offset
    if output_mode == 'head_tail':
        return remaining > max_output_bytes
    if output_mode != 'page':
        return False
    if incremental:
        return complete and not ok and remaining > max_output_bytes
    return bool(job.dropped_bytes and offset < len(job.output))


class InvalidOffset(ValueError):
    def __init__(self, message, next_offset):
        super().__init__(message)
        self.next_offset = next_offset


def _segment(job, offset):
    head_end, tail_start = len(job.output), job.total_bytes - len(job.tail)
    if head_end <= offset < tail_start:
        offset = tail_start
    segment, start = (job.output, 0) if offset < head_end else (job.tail, tail_start)
    local = offset - start
    if local < len(segment) and segment[local] & 0xC0 == 0x80:
        raise InvalidOffset("offset splits a UTF-8 character; use next_offset.", start + utf8_start(segment, local))
    return segment, local, offset


def output_page(job, offset, max_output_bytes, output_mode, *, incremental, complete, ok):
    """Slice retained, already redacted bytes while the caller holds job.lock."""
    size = job.total_bytes
    if offset > size:
        raise InvalidOffset("offset exceeds the output; use next_offset.", size)
    latest = job.tail if job.dropped_bytes else job.output
    requested_offset = offset
    tail_preview = False
    if output_mode == "tail":
        text = bytes(latest[-max_output_bytes:]).decode("utf-8", errors="ignore")
        offset = size - len(text.encode("utf-8"))
    else:
        segment, local, offset = _segment(job, offset)
        tail_preview = needs_tail_preview(
            job, output_mode, offset, max_output_bytes,
            incremental=incremental, complete=complete, ok=ok)
        budget = page_budget(output_mode, max_output_bytes,
                             tail_preview=tail_preview, incremental=incremental, ok=ok)
        text = bytes(segment[local:local + budget]).decode("utf-8", errors="ignore")
    end = offset + len(text.encode("utf-8"))
    result = {"output": text, "offset": offset, "next_offset": end, "has_more": end < size,
              "truncated": (output_mode == "tail" and offset > 0) or end < size or job.dropped_bytes > 0}
    if output_mode != "page":
        result["output_mode"] = output_mode
    if output_mode == "page" and offset != requested_offset:
        result["skipped_range"] = {"start": requested_offset, "end": offset}
    if tail_preview:
        preview = bytes(latest[-(max_output_bytes - (end - offset)):]).decode("utf-8", errors="ignore")
        result.update(output_tail=preview, output_tail_offset=size - len(preview.encode("utf-8")),
                      output_tail_end_offset=size)
    return result


def retention_info(job):
    size = job.total_bytes
    head_end, tail_start = len(job.output), size - len(job.tail)
    result = {"captured_bytes": head_end + len(job.tail), "total_bytes": size,
              "head_end_offset": head_end, "tail_start_offset": tail_start,
              "dropped_bytes": job.dropped_bytes, "output_limit_reached": job.dropped_bytes > 0}
    if job.dropped_bytes:
        result["omitted_range"] = {"start": head_end, "end": tail_start}
    return result
