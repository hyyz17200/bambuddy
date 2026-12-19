import { describe, expect, it } from 'vitest';
import { i18nReady, localeBackend } from '../../i18n';
import i18n from '../../i18n';
import layoutSource from '../../components/Layout.tsx?raw';
import fileManagerSource from '../../pages/FileManagerPage.tsx?raw';
import printersPageSource from '../../pages/PrintersPage.tsx?raw';
import clientSource from '../../api/client.ts?raw';

describe('hyyz17200 mount points', () => {
  it('adds the fork strings to the bundled English', async () => {
    await i18nReady;
    expect(i18n.getResource('en', 'translation', 'hyyz17200.inAppUpdateLocked')).toMatch(/disabled on this fork/);
  });

  it('adds the fork strings to a language loaded on demand, keeping upstream strings', async () => {
    const loaded = await new Promise<Record<string, unknown>>((resolve, reject) => {
      localeBackend.read('zh-CN', 'translation', (error, data) => {
        if (error) reject(error);
        else resolve(data as Record<string, unknown>);
      });
    });

    expect(loaded.nav).toBeDefined();
    expect(loaded.hyyz17200).toMatchObject({ inAppUpdateLocked: expect.stringContaining('fork') });
  });

  it('keeps the slice-as-designed button on the file manager toolbar', () => {
    expect(fileManagerSource).toContain('<SliceAsDesignedButton selected={selectedFiles} files={selectableFiles} />');
  });

  it('sends the printer cards\' queues through the fork route', () => {
    expect(clientSource).toContain(
      'expandHyyz17200PrinterQueues(await request<Hyyz17200PrinterQueues>(hyyz17200PrinterQueuesPath(ids, status)))',
    );
    expect(clientSource).not.toContain('`/bulk/printer-queues?');
  });

  it('keeps the bulk add button next to Add Printer', () => {
    expect(printersPageSource).toContain('<PrinterImportButton inMenu={inMenu} />');
  });

  it('keeps the stop-taking-jobs button left of the camera button', () => {
    const at = printersPageSource.indexOf('{hyyz17200Intake.footerButton(footerIconButtonClass)');
    expect(at).toBeGreaterThan(-1);
    expect(printersPageSource.indexOf('onClick={() => openCameraIn(cameraViewMode)}', at)).toBeGreaterThan(at);
  });

  it('keeps the notes marker beside the printer name', () => {
    expect(printersPageSource).toContain('{hyyz17200Intake.nameBadge');
  });

  it('keeps the quick Select toggle lent from the printer page', () => {
    expect(printersPageSource).toContain('useHyyz17200SelectToggle(selectionMode,');
  });

  it('keeps the quick buttons in the Layout', () => {
    expect(layoutSource).toContain('<Hyyz17200HeaderSelect');
    expect(layoutSource).toContain('{!hyyz17200HideBugReport && <button');
    expect(layoutSource).toContain('showTrigger={!isSidebarCompact && !hyyz17200HideBugReport}');
  });
});
