"""Matched seeded maintenance problems. Neither prompts nor acceptance depend on file paths."""
from dataclasses import dataclass

REVISIONS = {'before': 'e35ef70', 'after': '7c9e0f0'}


@dataclass(frozen=True)
class Case:
    prompt: str
    query: str
    mutations: tuple[tuple[str, str], ...]


CASES = {
    'unicode': Case('修复命令分页：输出含汉字和 emoji 时，下一页应从上页结束的 UTF-8 字节位置继续，不重复、不丢字。',
                    'next_offset', (('end = offset + len(text.encode("utf-8"))', 'end = offset + len(text)'),)),
    'gap': Case('超长作业日志中间被丢弃。从缺口第一个字节翻页应跳到保留尾段并报告跳过范围；检索尾段须返回绝对位置。',
                'skipped_range', (('offset = tail_start', 'offset = tail_start + 1'),
                                  ('return base + index', 'return index'))),
    'tail': Case('失败的命令默认头尾预览应把四分之三预算留给结尾；成功时各半。尾段偏移量必须是绝对字节位置。',
                 'output_tail_offset', (('4 if not ok and (output_mode', '2 if not ok and (output_mode'),
                                        ('output_tail_offset=size - len(preview.encode("utf-8"))',
                                         'output_tail_offset=size - len(preview)'))),
    'timeout': Case('命令超时与主动取消必须返回各自的错误码，即使退出码为零也不能算成功。',
                    'COMMAND_TIMEOUT', (('"COMMAND_TIMEOUT" if status == "timed_out" else "COMMAND_CANCELLED"',
                                         '"COMMAND_CANCELLED" if status == "timed_out" else "COMMAND_TIMEOUT"'),)),
    'steps': Case('展开链式命令详情时，主命令是第 1 步，后续步骤和对应退出码编号要一致。',
                  '步骤', (("enumerate(args['then'], 2)", "enumerate(args['then'], 1)"),)),
    'image': Case('缩放后的图片工具详情应同时给出实际尺寸和原图宽高，未缩放时不要重复。',
                  'source_width', (("原图 {result['source_width']}×{result['source_height']}",
                                    "原图 {result['source_height']}×{result['source_width']}"),)),
    'match': Case('搜索详情只在实际截断的命中行上显示行已截断提示，保留上下文行号。',
                  'line_truncated', (('if item.get("line_truncated") else', 'if not item.get("line_truncated") else'),)),
    'poll': Case('历史中展开轮询详情时要显示原始命令；独立命令仍显示自身内容。',
                 'poll_source', (('(record.poll_source or args).get("command")', 'args.get("command")'),)),
    'timer': Case('终端状态栏中任务累计秒数与本轮秒数相等时不要显示两遍；不同或没有累计时仍显示本轮秒数。',
                  '任务累计', (('task is None or task != step', 'task is None or task == step'),)),
    'defaults': Case('恢复发现工具的默认分页：读取默认 48 行、搜索默认 20 条。显式较小上限仍生效，工具描述也要一致。',
                     'DEFAULT_LIMIT', (('READ_FILE_DEFAULT_LIMIT = 48', 'READ_FILE_DEFAULT_LIMIT = 32'),
                                       ('SEARCH_DEFAULT_LIMIT = 20', 'SEARCH_DEFAULT_LIMIT = 10'))),
    'copy': Case('从终端记录复制时，完整选中的展开制表符还原为一个制表符，部分选中保留空格，装饰不应复制。',
                 'decorations', (("(a, b, '\\t') for a, b in tabs", "(a, b, ' ') for a, b in tabs"),)),
    'receipt': Case('历史压缩丢弃过大的最新工具组时，回执须保留执行结果的退出码和完成状态，但不要重复展示日志。',
                    'archive ID', (('("ok", "exit_code", "error_code", "complete")',
                                    '("ok", "error_code", "complete")'),)),
}
