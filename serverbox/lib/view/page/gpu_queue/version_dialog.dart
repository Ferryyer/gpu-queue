import 'package:material_ui/material_ui.dart';
import 'package:server_box/core/gpu_queue/presentation.dart';

class QueueVersionDialog extends StatefulWidget {
  const QueueVersionDialog({
    super.key,
    required this.task,
    required this.action,
    required this.submit,
  });

  final Map<String, dynamic> task;
  final QueueTaskAction action;
  final Future<String> Function(Map<String, dynamic>) submit;

  @override
  State<QueueVersionDialog> createState() => _QueueVersionDialogState();
}

class _QueueVersionDialogState extends State<QueueVersionDialog> {
  final _form = GlobalKey<FormState>();
  final Map<String, String> _fields = {};
  late String _type;
  bool _saving = false;
  String? _error;

  @override
  void initState() {
    super.initState();
    final resources = widget.task['resources'] as Map;
    _type = resources['type'] as String;
    _fields.addAll({
      'title': '${widget.task['name']}',
      'description': '${widget.task['description'] ?? ''}',
      'gpus': '${resources['gpus']}',
      'memory_gb': '${resources['memory_gb'] ?? ''}',
      'estimated_hours': '${resources['estimated_hours']}',
      'runtime_limit_seconds': '${widget.task['runtime_limit_seconds'] ?? ''}',
    });
  }

  Future<void> _save() async {
    if (_saving || !_form.currentState!.validate()) return;
    final limit = int.tryParse(_fields['runtime_limit_seconds']!.trim());
    final body = {
      'digest': widget.task['digest'],
      'title': _fields['title']!.trim(),
      'description': _fields['description'],
      'resources': {
        'type': _type,
        'gpus': int.parse(_fields['gpus']!.trim()),
        'memory_gb': double.tryParse(_fields['memory_gb']!.trim()),
        'estimated_hours': double.parse(_fields['estimated_hours']!.trim()),
      },
      if (widget.task['runtime_limit_editable'] == true &&
          limit != widget.task['runtime_limit_seconds'])
        'runtime_limit_seconds': limit,
    };
    setState(() {
      _saving = true;
      _error = null;
    });
    try {
      final taskId = await widget.submit(body);
      if (mounted) Navigator.pop(context, taskId);
    } catch (error) {
      if (mounted) {
        setState(() {
          _saving = false;
          _error = error is StateError ? error.message.toString() : '$error';
        });
      }
    }
  }

  Widget _field(
    String name,
    String label, {
    int lines = 1,
    int? maxLength,
    TextInputType? keyboard,
    String? hint,
    String? Function(String)? validate,
  }) => TextFormField(
    initialValue: _fields[name],
    enabled: !_saving,
    decoration: InputDecoration(labelText: label, hintText: hint),
    maxLines: lines,
    maxLength: maxLength,
    keyboardType: keyboard,
    onChanged: (value) => _fields[name] = value,
    validator: validate == null ? null : (value) => validate(value!.trim()),
  );

  @override
  Widget build(BuildContext context) => PopScope(
    canPop: !_saving,
    child: AlertDialog(
      title: Text(widget.action.label),
      content: SizedBox(
        width: 400,
        child: SingleChildScrollView(
          child: Form(
            key: _form,
            child: Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                Text(
                  '${widget.task['name']} · ${QueuePresentation.version(widget.task)}',
                ),
                _field(
                  'title',
                  '标题',
                  maxLength: 160,
                  validate: (value) => value.isEmpty ? '请输入标题' : null,
                ),
                _field('description', '说明', lines: 3),
                _field(
                  'gpus',
                  '卡数',
                  keyboard: TextInputType.number,
                  validate: (value) {
                    final count = int.tryParse(value);
                    return count != null && count >= 1 && count <= 8
                        ? null
                        : '请输入 1–8 的整数';
                  },
                ),
                _field(
                  'memory_gb',
                  '每卡显存（GB）',
                  hint: '未指定',
                  keyboard: const TextInputType.numberWithOptions(
                    decimal: true,
                  ),
                  validate: (value) {
                    final memory = double.tryParse(value);
                    return value.isEmpty ||
                            (memory != null && memory.isFinite && memory > 0)
                        ? null
                        : '请输入正数或留空';
                  },
                ),
                _field(
                  'estimated_hours',
                  '预计时长（小时）',
                  keyboard: const TextInputType.numberWithOptions(
                    decimal: true,
                  ),
                  validate: (value) {
                    final hours = double.tryParse(value);
                    return hours != null && hours >= 2 / 60 && hours < 18
                        ? null
                        : '须至少 2 分钟且短于 18 小时';
                  },
                ),
                DropdownButtonFormField<String>(
                  initialValue: _type,
                  decoration: const InputDecoration(labelText: '资源类型'),
                  items: const [
                    DropdownMenuItem(value: 'H卡离线', child: Text('H卡离线')),
                    DropdownMenuItem(value: '4090联网', child: Text('4090联网')),
                  ],
                  onChanged: _saving ? null : (value) => _type = value!,
                ),
                if (widget.task['runtime_limit_editable'] == true)
                  _field(
                    'runtime_limit_seconds',
                    '硬时限（秒）',
                    hint: '无硬时限',
                    keyboard: TextInputType.number,
                    validate: (value) {
                      final limit = int.tryParse(value);
                      return value.isEmpty ||
                              (limit != null && limit >= 1 && limit < 64800)
                          ? null
                          : '请输入 1–64799 的整数或留空';
                    },
                  ),
                if (_error case final error?)
                  Padding(
                    padding: const EdgeInsets.only(top: 12),
                    child: Text(
                      error,
                      style: TextStyle(
                        color: Theme.of(context).colorScheme.error,
                      ),
                    ),
                  ),
              ],
            ),
          ),
        ),
      ),
      actions: [
        TextButton(
          onPressed: _saving ? null : () => Navigator.pop(context),
          child: const Text('取消'),
        ),
        FilledButton(
          onPressed: _saving ? null : _save,
          child: Text(
            widget.action == QueueTaskAction.revise ? '保存为新草稿' : '生成重试草稿',
          ),
        ),
      ],
    ),
  );
}
