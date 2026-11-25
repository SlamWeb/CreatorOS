import { queryOptions, useQuery } from "@tanstack/react-query";
import { studioApi } from "./client";
import type { CreatorDirectoryItem } from "./types";

const emptyDirectory: CreatorDirectoryItem[] = [];

export const creatorDirectoryOptions = queryOptions({
  queryKey: ["creators", "directory"],
  queryFn: ({ signal }) => studioApi.creatorDirectory(signal),
  staleTime: 5_000,
  retry: false,
});

export function useCreatorDirectory({ retryOnMount = true } = {}) {
  const directory = useQuery({ ...creatorDirectoryOptions, retryOnMount });
  return { ...directory, items: directory.data?.items ?? emptyDirectory };
}
