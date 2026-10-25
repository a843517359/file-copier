"""Display names for stored operation types; persisted values stay unchanged."""
_OPERATION_LABELS = {
    '文件拷贝': '复制文件',
    '目录补齐': '补齐文件夹',
    '删除': '删除文件',
    '移动': '移动文件',
    '批量重命名': '批量重命名',
    '重命名撤销': '撤销重命名',
}


def operation_label(value):
    return _OPERATION_LABELS.get(value, value)
