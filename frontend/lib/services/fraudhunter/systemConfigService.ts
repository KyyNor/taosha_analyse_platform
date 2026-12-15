import api from "../../api";

const BASE_PATH = "/fraudhunter/system-config";

// ============ 系统配置相关类型定义 ============

export interface SystemConfig {
  id: number;
  config_category: string;
  config_key: string;
  config_desc: string;
  config_type: string;
  config_value: {
    value: any;
  };
  sql_in_convert: boolean;
  sort_order: number;
  created_at: string;
  updated_at: string;
}

export interface SystemConfigCreate {
  config_category: string;
  config_key: string;
  config_desc: string;
  config_type: string;
  config_value: {
    value: any;
  };
  sql_in_convert: boolean;
  sort_order: number;
}

export interface SystemConfigUpdate extends SystemConfigCreate {}

export interface SystemConfigListResponse {
  items: SystemConfig[];
  total: number;
  page: number;
  page_size: number;
}

export interface ExcelParseResponse {
  columns: string[];
  data: Record<string, any>[];
  row_count: number;
}

export interface ListParams {
  page?: number;
  page_size?: number;
  search?: string;
  category?: string;
}

// ============ 系统配置API ============

export const systemConfigService = {
  /**
   * 获取系统配置列表
   */
  async list(params: ListParams): Promise<SystemConfigListResponse> {
    const response = await api.get(BASE_PATH, { params });
    return response.data;
  },

  /**
   * 获取系统配置详情
   */
  async getById(id: number): Promise<SystemConfig> {
    const response = await api.get(`${BASE_PATH}/${id}`);
    return response.data;
  },

  /**
   * 创建系统配置
   */
  async create(data: SystemConfigCreate): Promise<SystemConfig> {
    const response = await api.post(BASE_PATH, data);
    return response.data;
  },

  /**
   * 更新系统配置
   */
  async update(id: number, data: SystemConfigUpdate): Promise<SystemConfig> {
    const response = await api.put(`${BASE_PATH}/${id}`, data);
    return response.data;
  },

  /**
   * 解析Excel文件
   */
  async parseExcel(file: File): Promise<ExcelParseResponse> {
    const formData = new FormData();
    formData.append('file', file);

    const response = await api.post(`${BASE_PATH}/parse-excel`, formData, {
      headers: {
        'Content-Type': 'multipart/form-data'
      }
    });
    return response.data;
  },

  /**
   * 导出配置（JSON列表数据）
   * @param configId 配置ID
   */
  async exportJsonList(configId: number): Promise<any> {
    const response = await api.get(`${BASE_PATH}/${configId}/export-json-list`, {
      responseType: 'blob'
    });
    return response;
  }
};

export default systemConfigService;

// -------------------------------------------------------------------------
// 省市卡BIN维表
// -------------------------------------------------------------------------

export interface ProvinceCardBinRecord {
  card_bin?: string;
  bank_name?: string;
  province?: string;
  city?: string;
}

export async function getProvinceCardBins(params?: {
  page?: number;
  page_size?: number;
  search?: string;
}) {
  const res = await api.get(`${BASE_PATH}/province-card-bins`, { params });
  return res.data; // { items[], total, page, page_size }
}

export async function updateProvinceCardBin(
  data: ProvinceCardBinRecord,
  method: "POST" | "PUT" | "DELETE",
  cardBin?: string, // 用于 PUT/DELETE 的路径参数
) {
  const encoded = cardBin ? encodeURIComponent(cardBin) : "";
  if (method === "DELETE") {
    const res = await api.delete(`${BASE_PATH}/province-card-bins/${encoded}`);
    return res.data;
  }
  const res =
    method === "POST"
      ? await api.post(`${BASE_PATH}/province-card-bins`, data)
      : await api.put(`${BASE_PATH}/province-card-bins/${encoded}`, data);
  return res.data;
}

// -------------------------------------------------------------------------
// 受害人录入维表
// -------------------------------------------------------------------------

export interface VictimEntryRecord {
  account_no?: string;
  account_name?: string;
}

export async function getVictimEntries(params?: {
  page?: number;
  page_size?: number;
  search?: string;
}) {
  const res = await api.get(`${BASE_PATH}/victim-entries`, { params });
  return res.data; // { items[], total, page, page_size }
}

export async function updateVictimEntry(
  data: VictimEntryRecord,
  method: "POST" | "PUT" | "DELETE",
  accountNo?: string, // 用于 PUT/DELETE 的路径参数
) {
  const encoded = accountNo ? encodeURIComponent(accountNo) : "";
  if (method === "DELETE") {
    const res = await api.delete(`${BASE_PATH}/victim-entries/${encoded}`);
    return res.data;
  }
  const res =
    method === "POST"
      ? await api.post(`${BASE_PATH}/victim-entries`, data)
      : await api.put(`${BASE_PATH}/victim-entries/${encoded}`, data);
  return res.data;
}

export interface ImportResult {
  success: boolean;
  message: string;
  total_rows: number;
  success_count: number;
  fail_count: number;
  errors?: string[];
  detail?: string; // 后端错误时可能返回此字段
}

export async function importVictimEntries(file: File): Promise<ImportResult> {
  const formData = new FormData();
  formData.append("file", file);

  const res = await api.post<ImportResult>(
    `${BASE_PATH}/victim-entries/import`,
    formData,
    {
      headers: {
        "Content-Type": "multipart/form-data",
      },
    }
  );

  return res.data;
}