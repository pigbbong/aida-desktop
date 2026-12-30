export type SidecarHealth = {
  reachable: boolean;
  status: "ok";
  service: string;
  version: string;
};
