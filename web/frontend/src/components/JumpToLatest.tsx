import { Icon } from "../umbra";

interface Props {
  onClick: () => void;
}

/** Floating pill that appears once the user has scrolled up in an active
 * feed, so live auto-scroll never fights someone reading back through
 * history -- standard chat-UX pattern. */
export function JumpToLatest({ onClick }: Props) {
  return (
    <div className="jump-to-latest-wrap">
      <button type="button" className="jump-to-latest" onClick={onClick}>
        <Icon name="arrow-down" size={12} />
        Jump to latest
      </button>
    </div>
  );
}
