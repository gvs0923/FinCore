export default function GeneratedBadge({ generator }: { generator: string }) {
  const template = generator === "template";
  return (
    <span className={`rounded px-2 py-0.5 text-[11px] font-semibold uppercase tracking-wider ${
      template
        ? "bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-300"
        : "bg-amber-100 text-amber-700 dark:bg-amber-500/10 dark:text-amber-400"}`}>
      {template ? "Template" : "AI-generated"}
    </span>
  );
}
