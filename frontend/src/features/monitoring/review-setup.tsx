import { CopyableCode } from '@/components/copy-button';
import type { Snapshot } from '../../types';

/** A relay has no snapshot until the local monitor connects for the first time. */
export function awaitingSnapshot(data: Snapshot) {
  return data.generated_at == null;
}

/** Explains the two ways to bring a repository into the review scope. */
export function RepositorySetup({ id }: { readonly id?: string }) {
  return (
    <div id={id} className="callout basis-full">
      <p>
        <strong>No review repositories are configured.</strong> On the computer
        running OpsWatch, add one to <code>repair.repositories</code> in the
        configuration. To include every repository your signed-in GitHub account
        owns, run{' '}
        <CopyableCode
          text="opswatch auto-reviews on --account YOUR_LOGIN"
          label="Copy account review command"
        />
      </p>
    </div>
  );
}
