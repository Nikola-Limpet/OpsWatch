import { screen } from '@testing-library/react';
import userEvent, { type UserEvent } from '@testing-library/user-event';

/** Opens a select and picks an option by its visible label. */
export async function choose(
  trigger: HTMLElement,
  option: string,
  user: UserEvent = userEvent.setup(),
) {
  await user.click(trigger);
  await user.click(await screen.findByRole('option', { name: option }));
}
