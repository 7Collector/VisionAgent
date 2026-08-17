import type { UserMessage } from "../lib/turns";
import { Icon } from "../umbra";

interface Props {
  message: UserMessage;
}

/** A message the user queued into the running agent (see
 * web/runs.py's RunManager.send_message) -- right-aligned and accent-tinted
 * so it reads as distinct from a TurnCard's model commentary. */
export function UserMessageBubble({ message }: Props) {
  return (
    <div className="user-message-bubble">
      <p className="user-message-bubble-text">{message.text}</p>
      <span className="user-message-bubble-avatar">
        <Icon name="user" size={12} />
      </span>
    </div>
  );
}
