import { Storage } from "@google-cloud/storage";
import { config } from "../config";

export const storage = new Storage({
  credentials: config.GCS_CREDENTIALS
    ? JSON.parse(atob(config.GCS_CREDENTIALS))
    : undefined,
});
