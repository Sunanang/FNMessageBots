# 飞书（群机器人 Webhook）

[← 推送渠道总览](../notification-channels.md) · [← README](../../README.md)

## 添加飞书机器人

首先登录飞书个人账号
然后新建群聊
![创建机器人步骤 1](images/feishu-step1.png)
飞书可以创建群聊没有必须两个人的限制，所以可以直接创建，
<span style="color: #c62828;"><strong>而且要注意，一定不要拉取外部人员，也就是说，如果你是个人账户，就不要拉任何人</strong></span>

创建好后，点击...，点击设置
![创建机器人步骤 1](images/feishu-step2.png)
添加群机器人
![创建机器人步骤 1](images/feishu-step3.png)
选择自定义机器人
![创建机器人步骤 1](images/feishu-step4.png)
![创建机器人步骤 1](images/feishu-step5.png)
![创建机器人步骤 1](images/feishu-step6.png)
到这步已经完成了，安全设置可以不用设置，如果需要设置，和钉钉一样，参考钉钉的安全设置
到这里，飞书配置完成，复制WebHoook地址到项目，然后选择飞书渠道，粘贴即可
![创建机器人步骤 1](images/feishu-step7.png)
![创建机器人步骤 1](images/feishu-step8.png)

## 自定义消息样式

在「推送渠道」里添加飞书地址，展开表格下方的「飞书请求体模板」。所有飞书地址共用这一份模板。留空时仍发送默认文本，其他渠道不受影响。

例如，粘贴以下 JSON 即可用卡片显示通知。点击「保存配置」后用「发送测试」验证。

```json
{
  "msg_type": "interactive",
  "card": {
    "header": {"title": {"tag": "plain_text", "content": "{title}"}},
    "elements": [
      {"tag": "div", "text": {"tag": "plain_text", "content": "{content}\n{time}"}}
    ]
  }
}
```

模板需包含非空字符串 `msg_type`。在 JSON 字符串值里可使用 `{title}`（标题）、`{content}`（正文）、`{text}`（合并后的完整文本）和 `{time}`（发送时间）。引号、换行和反斜杠会自动转义，消息中的占位符不会再次展开。极简推送的正文可能为空，需要完整通知时可用 `{text}`。

直接编辑 `config.json` 时，`feishu_payload_template` 的值是 JSON 字符串。例如，给默认文本加上发送时间可写为

```json
{"feishu_payload_template": "{\"msg_type\":\"text\",\"content\":{\"text\":\"{time} {text}\"}}"}
```

## 捐赠

创作不易，为了项目的稳定和可持续发展，欢迎大家捐赠支持
<table>
  <tr>
    <td><img src="../../assets/icons/wechat_pay.jpg" width="300" alt="图1说明" /></td>
    <td><img src="../../assets/icons/ali_pay.jpg" width="300" alt="图2说明" /></td>
  </tr>
</table>
