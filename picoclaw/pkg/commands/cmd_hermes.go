package commands

// Hermes commands are answered OUTSIDE PicoClaw: llm_proxy.py intercepts the agent's LLM request
// (no tokens used). These definitions only put them in the Telegram menu (and /help).
// Handler is nil on purpose: the executor then returns OutcomePassthrough, so the message
// continues to the agent -> llm_proxy.py exactly as before.
func hermesCommands() []Definition {
	return []Definition{
		{Name: "log", Aliases: []string{"logs"}, Description: "Send server and PicoClaw logs as a zip", Usage: "/log"},
		{Name: "waqr", Description: "Send the WhatsApp link QR as a photo", Usage: "/waqr"},
		{Name: "waallow", Description: "Show or edit the WhatsApp allow list", Usage: "/waallow [add|remove <number>]"},
	}
}
