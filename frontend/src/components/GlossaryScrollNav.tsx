import { useRef } from "react";
import { ChevronDown, ChevronUp } from "lucide-react";
import { useMessages } from "@/locales";
import { IconButton } from "./IconButton";
import styles from "./GlossaryScrollNav.module.css";

export function GlossaryScrollNav() {
  const labels = useMessages().glossaryScrollNav;
  const host = useRef<HTMLDivElement>(null);
  const scrollTo = (edge: "top" | "bottom") => {
    const page = host.current?.closest("[data-page-scroll]");
    page?.scrollTo({ top: edge === "top" ? 0 : page.scrollHeight, behavior: "smooth" });
  };
  return (
    <div ref={host} className={styles.host} data-scroll-nav>
      <IconButton label={labels.top} onClick={() => scrollTo("top")}>
        <ChevronUp size={16} />
      </IconButton>
      <IconButton label={labels.bottom} onClick={() => scrollTo("bottom")}>
        <ChevronDown size={16} />
      </IconButton>
    </div>
  );
}
