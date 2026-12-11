export const PRIORITY_OPTIONS = [
  { value: 0, label: "None" },
  { value: 1, label: "Low" },
  { value: 2, label: "Medium" },
  { value: 3, label: "High" },
  { value: 4, label: "Urgent" },
] as const;

export function getPriorityMeta(priority: number | undefined): {
  label: string;
  badgeClass: string;
} | null {
  switch (priority) {
    case 4:
      return {
        label: "Urgent",
        badgeClass: "bg-red-500/20 text-red-300 border-red-500/40",
      };
    case 3:
      return {
        label: "High",
        badgeClass: "bg-amber-500/20 text-amber-300 border-amber-500/40",
      };
    case 2:
      return {
        label: "Medium",
        badgeClass: "bg-sky-500/20 text-sky-300 border-sky-500/40",
      };
    case 1:
      return {
        label: "Low",
        badgeClass: "bg-zinc-500/20 text-zinc-300 border-zinc-500/40",
      };
    default:
      return null;
  }
}
