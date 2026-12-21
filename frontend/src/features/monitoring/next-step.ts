const nouns: Record<string, string> = {
  diagnose: 'an agent investigation',
  fix: 'a code repair',
  incident: 'incident evidence',
};
const actions: Record<string, string> = {
  diagnose: 'Start an agent investigation',
  fix: 'Start a code repair',
  incident: 'Review incident evidence',
};

/**
 * Replaces Telegram commands with dashboard wording. Keep this mapping equal to
 * `next_step_text()` in formatting.py. An older worker can still send raw text.
 */
export function nextStepText(value?: string | null) {
  return (value || 'Review the recorded evidence.')
    .replace(
      /(?<!\S)([(["'\x60“‘]*)(?:(Use|Run|Send)\s+)?\/(diagnose|fix|incident)(?:\s+OW-[0-9]+)?(?!\s+OW-[0-9])((?:[)\]"'\x60”’]*[,;][(["'\x60“‘]*\/(?:diagnose|fix|incident)(?:\s+OW-[0-9]+)?(?!\s+OW-[0-9]))*)([.,;:!?)\]"'\x60”’]*)(?!\S)/gi,
      (_match, opening: string, verb: string | undefined, command: string, rest: string, closing: string) =>
        opening +
        (verb ? actions : nouns)[command.toLowerCase()] +
        rest.replace(/\/([a-z]+)(?:\s+OW-[0-9]+)?/gi, (_, name: string) => nouns[name.toLowerCase()]) +
        closing,
    )
    .trim();
}
