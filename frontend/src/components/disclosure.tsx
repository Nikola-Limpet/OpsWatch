import type { ReactNode } from 'react';
import { ChevronDown } from 'lucide-react';
import { cn } from '@/lib/utils';
import { Button } from './ui/button';
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from './ui/collapsible';

export function Disclosure({
  label,
  className,
  defaultOpen = false,
  children,
}: {
  readonly label: ReactNode;
  readonly className?: string;
  readonly defaultOpen?: boolean;
  readonly children: ReactNode;
}) {
  return (
    <Collapsible defaultOpen={defaultOpen} className={cn('disclosure', className)}>
      <CollapsibleTrigger asChild>
        <Button type="button" variant="ghost" className="disclosure-trigger">
          {label}
          <ChevronDown data-icon="inline-end" aria-hidden="true" />
        </Button>
      </CollapsibleTrigger>
      <CollapsibleContent>{children}</CollapsibleContent>
    </Collapsible>
  );
}
