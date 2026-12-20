import { useMessages } from "@/locales";
import type { Language } from "@/bridge";
import { Select } from "./Select";

const LANGUAGE_IDS: Language[] = [
  "kr",
  "zh",
  "zh-Hant",
  "en",
  "ja",
  "ru",
  "ar",
  "de",
  "fr",
  "pl",
  "es",
  "it",
  "pt",
  "hu",
  "tr",
  "th",
  "id",
  "vi",
];

interface LanguageSelectProps {
  value: Language;
  onChange: (next: Language) => void;
  ariaLabel: string;
  variant?: "plain" | "field";
}

export function LanguageSelect({
  value,
  onChange,
  ariaLabel,
  variant,
}: LanguageSelectProps) {
  const messages = useMessages();
  return (
    <Select
      aria-label={ariaLabel}
      variant={variant}
      value={value}
      onChange={(event) => onChange(event.target.value as Language)}
    >
      {LANGUAGE_IDS.map((id) => (
        <option key={id} value={id}>
          {messages.language.options[id]}
        </option>
      ))}
    </Select>
  );
}
