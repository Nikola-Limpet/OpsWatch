import type { ReactElement, ReactNode } from 'react';
import { Tooltip, TooltipContent, TooltipTrigger } from './ui/tooltip';

/** Shows supplementary text on hover or focus. Icon buttons still need an aria-label. */
export function Hint({
  label,
  children,
}: {
  readonly label?: ReactNode;
  readonly children: ReactElement;
}) {
  if (!label) return children;
  return (
    <Tooltip>
      <TooltipTrigger asChild>{children}</TooltipTrigger>
      <TooltipContent>{label}</TooltipContent>
    </Tooltip>
  );
}
