# Pausing a conversation from another device

Use a private chat shared by two paired desktops. Use a harmless writing task so stopping it has no external effects.

| Action | Expected result |
| --- | --- |
| Start a turn from Windows that needs a wording choice. While it waits, queue a follow-up from the Mac. | The same pending question and the queued Mac message appear on both devices. |
| Stop the current turn on Windows. | The question disappears. The follow-up remains paused with its original text and sender. |
| Resume the queued item on Windows. | Exactly one new turn starts, attributed to the Mac. The reply uses the context from before the interruption. |
| Try to resume the original queue entry again from the other device. | The stale action is refused. No additional turn appears. |

In the live run against service 1.0.72, the second resume returned HTTP 409. The final two turns were the stopped task and the completed Mac message. The queue was empty and the reply retained the earlier nickname. Both actions were issued manually through the paired clients’ service interface.
