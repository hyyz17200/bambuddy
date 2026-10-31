import { Loader2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';

/** A tile that has not had a frame since it opened: frames from before are not shown. */
export function WallFrameWaiting() {
  const { t } = useTranslation();
  return (
    <div className="absolute inset-0 flex flex-col items-center justify-center gap-1 text-bambu-gray/70">
      <Loader2 className="h-6 w-6 animate-spin" aria-hidden="true" />
      <span className="text-xs">{t('hyyz17200.camWall.waitingFrame')}</span>
    </div>
  );
}
