import type { ReactNode } from 'react';
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from './ui/select';

type Option = { readonly value: string; readonly label: string };

type SelectMenuProps = {
  readonly value: string;
  readonly onValueChange: (value: string) => void;
  readonly id?: string;
  readonly 'aria-label': string;
  readonly placeholder?: string;
  readonly disabled?: boolean;
  readonly className?: string;
} & (
  | { readonly options: readonly Option[]; readonly children?: never }
  | { readonly options?: never; readonly children: ReactNode }
);

/** A themed select. Pass `options`, or `SelectGroup` children for grouped items. */
export function SelectMenu({
  value,
  onValueChange,
  placeholder,
  disabled,
  options,
  children,
  ...trigger
}: SelectMenuProps) {
  return (
    <Select
      value={value}
      disabled={disabled}
      // Inside a form, Radix mirrors the value to a hidden native select. That
      // select can report an empty value, which is never one of our options.
      onValueChange={(next) => {
        if (next) onValueChange(next);
      }}
    >
      <SelectTrigger {...trigger}>
        <SelectValue placeholder={placeholder} />
      </SelectTrigger>
      <SelectContent
        position="popper"
        align="start"
        aria-label={`${trigger['aria-label']} options`}
      >
        {options ? (
          <SelectGroup>
            {options.map((option) => (
              <SelectItem key={option.value} value={option.value}>
                {option.label}
              </SelectItem>
            ))}
          </SelectGroup>
        ) : (
          children
        )}
      </SelectContent>
    </Select>
  );
}
