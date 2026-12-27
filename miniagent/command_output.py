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
