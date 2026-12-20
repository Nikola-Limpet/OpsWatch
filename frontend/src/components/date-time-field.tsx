import { useState } from 'react';
import { CalendarIcon } from 'lucide-react';
import { Button } from './ui/button';
import { Calendar } from './ui/calendar';
import { Field, FieldLabel } from './ui/field';
import { Input } from './ui/input';
import { Popover, PopoverContent, PopoverTrigger } from './ui/popover';

const pad = (value: number) => String(value).padStart(2, '0');

function isoDay(date: Date) {
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

/** Edits a local `YYYY-MM-DDTHH:mm` value, the same format as datetime-local. */
export function DateTimeField({
  id,
  label,
  value,
  onChange,
}: {
  readonly id: string;
  readonly label: string;
  readonly value: string;
  readonly onChange: (value: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const [day = '', time = ''] = value.split('T');
  const selected = day ? new Date(`${day}T00:00`) : undefined;
  return (
    <Field className="studio-field">
      <FieldLabel htmlFor={id}>{label}</FieldLabel>
      <div className="flex gap-2">
        <Popover open={open} onOpenChange={setOpen}>
          <PopoverTrigger asChild>
            <Button
              id={id}
              type="button"
              variant="outline"
              className="min-w-0 flex-1 justify-start"
            >
              <CalendarIcon data-icon="inline-start" aria-hidden="true" />
              {selected
                ? selected.toLocaleDateString(undefined, { dateStyle: 'medium' })
                : 'Choose a date'}
            </Button>
          </PopoverTrigger>
          <PopoverContent className="w-auto p-0" align="start">
            <Calendar
              mode="single"
              selected={selected}
              defaultMonth={selected}
              onSelect={(date) => {
                if (date) onChange(`${isoDay(date)}T${time || '00:00'}`);
                setOpen(false);
              }}
            />
          </PopoverContent>
        </Popover>
        <Input
          type="time"
          aria-label={`${label}, time of day`}
          className="date-time-input w-auto"
          value={time}
          disabled={!day}
          onChange={(event) =>
            onChange(`${day}T${event.target.value || '00:00'}`)
          }
        />
      </div>
    </Field>
  );
}
