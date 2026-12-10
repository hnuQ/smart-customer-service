# 转人工后停止自动回复修复

日期：2026-12-10

## 问题

`SessionRuntime`已有`handed_off`字段，但没有任何写入路径。`transfer_to_human`只创建工单，后续同会话聊天仍会调用Agent，与工具说明中的“转接后请停止自动答复”不一致。

## 根因

工具执行结果没有转换为会话状态，聊天入口也没有检查`handed_off`。

## 修改

- `backend/service.py`
  - 在成功解析到`transfer_to_human`的`success=True`结果后，记录本轮已转人工。
  - 本轮流正常结束后，将会话标记为`handed_off=True`。
  - 后续聊天直接返回`meta`、说明文本和`done`，不再调用Agent。
- `backend/tools/support.py`
  - 将“接入前仍可继续提问”改为“接入前智能客服将停止自动回复”，消除文案冲突。
- 新建会话仍使用默认自动回复状态。

## 回归测试

新增`tests/test_handoff.py`，覆盖：

- 成功转人工后同会话停止调用Agent。
- 已转人工会话返回明确提示和终态事件。
- 新会话仍正常调用Agent。
- 真实`ChatStreamer`能从工具结果识别成功转人工。
- 通过真实`httpx`调用创建会话、转人工并追问，确认工单只创建一次且追问不再调用工具。

四项测试通过。

## 参考依据

参考项目将会话状态作为是否继续自动处理的确定性门禁；本次只复用现有`handed_off`字段，没有引入审批系统、数据库或分布式运行时。

## 回滚

还原`backend/service.py`和`backend/tools/support.py`，并删除`tests/test_handoff.py`即可。已经置位的会话在服务重启后恢复默认状态。
