import { Download, Table2, Upload } from "lucide-react";
import type { ComicSnapshot } from "@/bridge";
import { useMessages } from "@/locales";
import { Menu } from "./Menu";
import { useTextTable } from "./tables";

export function TableMenu({ comic, isEmpty }: { comic: ComicSnapshot; isEmpty: boolean }) {
  const t = useMessages().comic;
  const { exportTexts, importTexts } = useTextTable(comic);
  return (
    <Menu
      label={t.table}
      icon={<Table2 size={18} />}
      items={[
        { label: t.exportTexts, icon: <Upload size={16} />, disabled: isEmpty, onPick: () => void exportTexts() },
        { label: t.importTexts, icon: <Download size={16} />, onPick: () => void importTexts() },
      ]}
    />
  );
}
