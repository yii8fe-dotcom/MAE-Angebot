import type { MatrixConfiguration } from "../../api/matrixTypes";

export function standardEntries(config: MatrixConfiguration) {
  if (!config.standard_snapshot)
    return { criteria: [], mandatory: [], requirements: [] };
  const template = config.template;
  const criteria =
    template.selected_profile_id === config.profile_id
      ? (template.current_criteria ?? [])
      : (template.profiles.find((p) => p.id === config.profile_id)?.criteria ??
        []);
  const extras = config.standard_snapshot.additions[config.profile_id];
  const profile = template.profiles.find((p) => p.id === config.profile_id);
  const mandatory = (profile?.mandatory ?? template.mandatory ?? []) as Array<{
    id: string;
  }>;
  return {
    criteria: [...criteria, ...(extras?.criteria ?? [])],
    mandatory: [...mandatory, ...(extras?.mandatory ?? [])],
    requirements: extras?.requirements ?? [],
  };
}
