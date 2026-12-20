import symbol from './assets/brand/opswatch-symbol.svg';
import welcome from './assets/brand/kip-welcome.webp';
import waiting from './assets/brand/kip-waiting.webp';
import investigating from './assets/brand/kip-investigating.webp';
import repairing from './assets/brand/kip-repairing.webp';
import glasses from './assets/brand/kip-glasses.webp';
import success from './assets/brand/kip-success.webp';
import warning from './assets/brand/kip-warning.webp';
import disconnected from './assets/brand/kip-disconnected.webp';
import microphone from './assets/brand/kip-microphone.webp';

const poses = {
  welcome,
  waiting,
  investigating,
  repairing,
  glasses,
  success,
  warning,
  disconnected,
  microphone,
};

export type MascotPose = keyof typeof poses;

export function BrandSymbol({ size = 28 }: { readonly size?: number }) {
  return (
    <img
      className="brand-symbol"
      src={symbol}
      width={size}
      height={size}
      alt=""
      aria-hidden="true"
    />
  );
}

// Illustrations accompany the recorded status text; they never establish health.
export function Mascot({
  pose = 'welcome',
  size = 112,
}: {
  readonly pose?: MascotPose;
  readonly size?: number;
}) {
  return (
    <img
      className="mascot"
      src={poses[pose]}
      width={size}
      height={size}
      alt=""
      aria-hidden="true"
      loading="lazy"
      decoding="async"
    />
  );
}

export function studioPose(
  role: string,
  chatPose: 'welcome' | 'investigating',
): MascotPose {
  if (role === 'report') return 'glasses';
  if (role === 'improvement') return 'repairing';
  return chatPose;
}

export function workPose(status: string): MascotPose {
  switch (status) {
    case 'running':
    case 'validating':
      return 'investigating';
    case 'coding':
      return 'repairing';
    case 'publishing':
    case 'reviewing':
      return 'glasses';
    case 'complete':
    case 'passed':
    case 'superseded':
    case 'pr_open':
      return 'success';
    case 'failed':
    case 'partial':
    case 'changes_requested':
    case 'blocked':
    case 'interrupted':
    case 'cancel_requested':
      return 'warning';
    default:
      return 'waiting';
  }
}
