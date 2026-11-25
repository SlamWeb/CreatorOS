import { queryOptions, type QueryClient } from "@tanstack/react-query";
import { studioApi } from "../../api/client";
import { creatorDirectoryOptions } from "../../api/useCreatorDirectory";

export const workspaceSeriesOptions = queryOptions({
  queryKey: ["series-all", "workspace-previews"],
  queryFn: ({ signal }) => studioApi.workspaceSeries(signal),
  staleTime: 5_000,
  retryOnMount: false,
});

export function prefetchWorkspaceDirectories(client: QueryClient) {
  return Promise.all([client.prefetchQuery(creatorDirectoryOptions), client.prefetchQuery(workspaceSeriesOptions)]);
}

// Account and series writes affect both the rail and overview. Keep their
// shared refresh contract here so feature owners do not maintain separate lists.
export async function refreshWorkspace(client: QueryClient) {
  await Promise.all(["series-all", "creators", "overview", "work-inbox"].map(key => client.invalidateQueries({ queryKey: [key] })));
}
