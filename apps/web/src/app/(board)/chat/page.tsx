import { Suspense } from "react";

import { ChatView } from "@/components/chat/chat-view";

/**
 * Chat — ask the world model and the documents a question, and open the sources
 * of the answer. `Suspense` because `ChatView` reads `?c=`, the open conversation.
 */
export default function ChatPage() {
  return (
    <Suspense fallback={null}>
      <ChatView />
    </Suspense>
  );
}
