//go:build whatsapp_native

package whatsapp

import (
	"context"
	"fmt"
	"sync"
	"time"

	"go.mau.fi/whatsmeow/types"
)

// whatsappMaxTyping caps how long one "typing..." indicator may run if the stop function is never called.
const whatsappMaxTyping = 10 * time.Minute

// whatsappTypingRefresh: WhatsApp hides "typing..." after ~10 s without a new presence update.
const whatsappTypingRefresh = 7 * time.Second

// StartTyping implements channels.TypingCapable. PicoClaw's BaseChannel calls it for every inbound message, so the
// sender sees "typing..." in WhatsApp while the agent works (like Telegram). The returned stop function is
// idempotent and sends "paused" so the indicator disappears when the reply is sent.
func (c *WhatsAppNativeChannel) StartTyping(_ context.Context, chatID string) (func(), error) {
	c.mu.Lock()
	client := c.client
	c.mu.Unlock()
	if client == nil || !client.IsConnected() || client.Store == nil || client.Store.ID == nil {
		return func() {}, fmt.Errorf("whatsapp not connected")
	}
	to, err := parseJID(chatID)
	if err != nil {
		return func() {}, err
	}

	send := func(state types.ChatPresence) {
		sctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		_ = client.SendChatPresence(sctx, to, state, types.ChatPresenceMediaText)
	}
	send(types.ChatPresenceComposing)

	runCtx, cancel := context.WithTimeout(context.Background(), whatsappMaxTyping)
	var once sync.Once
	stop := func() {
		once.Do(func() {
			cancel()
			send(types.ChatPresencePaused)
		})
	}
	go func() {
		ticker := time.NewTicker(whatsappTypingRefresh)
		defer ticker.Stop()
		for {
			select {
			case <-runCtx.Done():
				// timeout without stop(): clear the indicator too
				stop()
				return
			case <-ticker.C:
				send(types.ChatPresenceComposing)
			}
		}
	}()
	return stop, nil
}
