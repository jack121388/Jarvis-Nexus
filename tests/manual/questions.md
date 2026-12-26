# Answering a live follow-up on two desktops

Use two paired desktops and one private conversation in Office. Keep both windows visible. Use a harmless writing task and the signed-in model.

## Free text and a suggested answer

1. On Windows, ask for a short draft reminder. Ask for two structured questions about the name and tone before writing it.
2. Wait for both question windows to appear. Leave the first page empty and check that Next is disabled.
3. Type a name outside the suggestions without selecting a radio button. Check that free text becomes the active answer. Leave the other desktop untouched. It should still show a blank answer.
4. Go to the next question, select a tone by clicking its label, and choose Answer later. Reopen from the composer. Confirm the page and selection. Go back and check the name.
5. Return to page two and submit once. Check that both dialogs close, that only one follow-up is recorded and that the reply uses both answers.

In the 1.0.79 run the Windows composer, navigation, deferral, selection and submission were operated through the installed window. The Mac displayed the same request, kept the local draft separate and showed the final reminder. The Windows text came from the focused editor's accessibility interface. This run does not cover keyboard composition.

## The meaning of “this computer”

Ask the model to offer “this computer” and “another computer” as draft locations and name the selected computer in its final answer. Respond from the opposite device. Repeat in reverse with a fresh conversation.

In the live cross-device runs the paired service accepted both replies. The answer named Windows for the Windows-origin turn answered on the Mac and Mac for the Mac-origin turn answered on Windows. The Mac question window identified Windows as the original computer. The model had previously named the answering device in the first direction.

## Restore a pending question after an upgrade

Leave a live Mac question open on the service. Install both desktop updates and resume that conversation on each paired device. On Windows check the device hint, choose the local-computer option and submit. Confirm that the Mac dismisses the prompt on its own and the response names the original computer.

On 1.0.81 both installed clients opened the same question with no option selected and a disabled submit button. The Windows hint named Mac. A single selection through Windows UI Automation enabled the button. Invoking it closed both dialogs. Both Office views displayed the same answer naming the Mac. The Mac window was observed without sending mouse or keyboard events.

## Keep an unfinished answer private to the responding desktop

On Windows choose the free-text option without typing. Defer the question, reopen it and enter a unique draft. Check the other desktop before sending. Defer and reopen again. Answer from the other computer, inspect the original response on Windows and delete only that local copy.

On 1.0.82 the empty option no longer counted as an answer. With text entered, the Windows button changed to continue and reopening preserved the exact draft. The Mac prompt stayed blank. One answer from the paired Mac service closed both prompts and produced the same model response. A mouse click on Windows opened a read-only copy of the unsent draft. Confirming removal cleared the copy and left the shared answer intact. Text entry used the Windows accessibility interface. This did not exercise an input method editor or a Mac mouse click.

Point inspection of the continue button on Windows sometimes returned the underlying Office group despite the visible control responding to clicks and named invocation. Verify the element at the button's center independently of invoking it by name.
