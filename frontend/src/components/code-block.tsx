import { useState } from 'react';
import { WrapText } from 'lucide-react';
import { CopyButton } from './copy-button';
import { Hint } from './hint';
import { Button } from './ui/button';

/** Recorded SQL, JSON or a trace. Lines stay intact and scroll unless wrapped. */
export function CodeBlock({
  text,
  label,
}: {
  readonly text: string;
  /** Names the content, such as `query` in "Copy query". */
  readonly label: string;
}) {
  const [wrap, setWrap] = useState(false);
  return (
    <div className="code-block" data-wrap={wrap || undefined}>
      {/* Keyboard users need focus here to scroll a long line. */}
      <pre tabIndex={0}>{text}</pre>
      <div className="code-block-actions">
        <Hint label={wrap ? 'Keep lines intact' : 'Wrap long lines'}>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            aria-label={`Wrap ${label}`}
            aria-pressed={wrap}
            onClick={() => setWrap(!wrap)}
          >
            <WrapText aria-hidden="true" />
          </Button>
        </Hint>
        <CopyButton text={text} label={`Copy ${label}`} />
      </div>
    </div>
  );
}
