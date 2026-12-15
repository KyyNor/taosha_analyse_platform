/**
 * Next.js 权限中间件
 * 实现路由级权限检查和token验证
 */

import { NextRequest, NextResponse } from 'next/server'

// 不需要权限检查的公共路径
const PUBLIC_PATHS = [
  '/info',
  '/api/health',
  '/_next',
  '/favicon.ico',
  '/static',
  '/images',
  '/fonts'
]

// 默认首页路径（根路径 '/' 鉴权通过后统一重定向至此页，由目标页承担 RBAC 权限校验）
const DEFAULT_HOME_PATH = '/fraudhunter/alert-control-records'

// 管理员专用路径
const ADMIN_PATHS = [
  '/admin/departments',
  '/admin/roles', 
  '/admin/permissions',
  '/admin/login-records'
]

/**
 * 检查路径是否为公共路径
 */
function isPublicPath(pathname: string): boolean {
  return PUBLIC_PATHS.some(path => pathname.startsWith(path))
}

/**
 * 检查路径是否为根路径
 */
function isRootPath(pathname: string): boolean {
  return pathname === '/' || pathname === ''
}

/**
 * 构建包含 basePath 的默认首页目标路径
 */
function getHomeTargetPath(request: NextRequest): string {
  const basePath = request.nextUrl.basePath || process.env.NEXT_PUBLIC_BASE_PATH || ''
  return `${basePath}${DEFAULT_HOME_PATH}`
}

/**
 * 检查路径是否需要管理员权限
 */
function isAdminPath(pathname: string): boolean {
  return ADMIN_PATHS.some(path => pathname.startsWith(path))
}

/**
 * 从多个来源获取token（优先级：SearchParam > Cookie > Header）
 */
function getTokenFromRequest(request: NextRequest): { token: string | null, fromSearchParam: boolean } {
  // 1. 优先从URL参数获取token（首次跳转）
  const searchParams = request.nextUrl.searchParams
  const tokenFromParam = searchParams.get('token')
  if (tokenFromParam) {
    return { token: tokenFromParam, fromSearchParam: true }
  }
  
  // 2. 从cookie获取token（后续访问）
  const authToken = request.cookies.get('auth_token')?.value
  if (authToken) {
    return { token: authToken, fromSearchParam: false }
  }
  
  // 3. 从Authorization header获取token（API调用）
  const authHeader = request.headers.get('authorization')
  if (authHeader && authHeader.startsWith('Bearer ')) {
    return { token: authHeader.substring(7), fromSearchParam: false }
  }
  
  return { token: null, fromSearchParam: false }
}

/**
 * 调用后端API验证token并检查权限
 */
async function checkTokenAndPermission(token: string, pagePath: string): Promise<{
  valid: boolean
  isAdmin?: boolean
  hasPageAccess?: boolean
  userInfo?: any
  reason?: string
}> {
  try {
    // 中间件运行在服务器端，直接调用后端API（不通过Next.js代理）
    const backendUrl = process.env.BACKEND_URL || 'http://localhost:50011'

    // 1. 首先验证token并获取用户信息
    const userResponse = await fetch(`${backendUrl}/api/taosha/v1/login-records/current/info`, {
      method: 'GET',
      headers: {
        'Authorization': `Bearer ${token}`,
        'Content-Type': 'application/json'
      }
    })

    console.log("userResponse:" + userResponse.status)


    if (!userResponse.ok) {
      if (userResponse.status === 401) {
        return { valid: false, reason: 'expired_token' }
      } else if (userResponse.status === 403) {
        return { valid: false, reason: 'no_permission' }
      } else {
        return { valid: false, reason: 'invalid_token' }
      }
    }

    const userInfo = await userResponse.json()

    console.log("userResponse:" + JSON.stringify(userInfo, null, 2))

    // 2. 检查是否为管理员（完全依赖后端返回的 is_admin 字段）
    // 后端会根据实体的 is_admin 字段进行判断，不再硬编码角色名称
    const isAdmin = userInfo.is_admin === true

    // 2.5 根路径在 token 校验通过后直接放行给后续重定向，跳过对 '/' 的 check-access 调用
    if (isRootPath(pagePath)) {
      return {
        valid: true,
        isAdmin,
        hasPageAccess: true,
        userInfo
      }
    }

    // 3. 如果是管理员路径，直接检查管理员权限
    if (isAdminPath(pagePath)) {
      return {
        valid: true,
        isAdmin,
        hasPageAccess: isAdmin,
        userInfo,
        reason: isAdmin ? undefined : 'no_permission'
      }
    }

    // 4. 对于其他路径，调用权限检查API
    try {
      const permissionResponse = await fetch(`${backendUrl}/api/taosha/v1/permissions/check-access`, {
        method: 'POST',
        headers: {
          'Authorization': `Bearer ${token}`,
          'Content-Type': 'application/json'
        },
        body: JSON.stringify({ page_path: pagePath })
      })

      console.log("permissionResponse:" + permissionResponse.status)

      if (!permissionResponse.ok) {
        console.error(`Permission check failed: ${permissionResponse.status}`)
        // 权限检查API失败时，采用安全优先策略：拒绝访问
        return {
          valid: true,
          isAdmin,
          hasPageAccess: false,
          userInfo,
          reason: 'no_permission'  // 统一使用标准code
        }
      }

      const permissionData = await permissionResponse.json()

      console.log("permissionResponse:" + JSON.stringify(permissionData, null, 2))

      // 统一reason为标准code，确保info页面能正确显示提示
      // 优先使用后端返回的reason，如果没有则使用默认值
      let finalReason: string | undefined
      if (permissionData.has_access) {
        finalReason = undefined
      } else {
        // 后端应该返回标准reason code: 'no_permission' | 'page_not_found'
        // 如果后端返回了中文reason，映射为标准code
        finalReason = permissionData.reason || 'no_permission'
      }

      return {
        valid: true,
        isAdmin: permissionData.is_admin || isAdmin,
        hasPageAccess: permissionData.has_access,
        userInfo,
        reason: finalReason
      }

    } catch (error) {
      console.error('Permission check API error:', error)
      // API调用失败时，采用安全优先策略：拒绝访问
      return {
        valid: true,
        isAdmin,
        hasPageAccess: false,
        userInfo,
        reason: 'no_permission'  // 统一使用标准code
      }
    }

  } catch (error) {
    console.error('Token validation error:', error)
    return { valid: false, reason: 'invalid_token' }
  }
}

/**
 * 创建重定向到Info页面的响应
 */
function createInfoRedirect(request: NextRequest, reason: string, userInfo?: any): NextResponse {
  const url = new URL(request.url)
  const basePath = process.env.NEXT_PUBLIC_BASE_PATH || ''
  url.pathname = `${basePath}/info`
  url.search = '' // 清除现有的查询参数
  url.searchParams.set('reason', reason)
  
  if (userInfo) {
    url.searchParams.set('user_name', userInfo.user_name)
    url.searchParams.set('user_id', userInfo.user_id)
  }
  
  return NextResponse.redirect(url)
}

/**
 * 创建带token cookie的重定向响应
 */
function createRedirectWithTokenCookie(request: NextRequest, token: string, targetPath?: string): NextResponse {
  // 构建重定向URL，保持basePath
  const url = new URL(request.url)

  // 如果指定了目标路径，使用目标路径；否则使用当前路径
  if (targetPath) {
    url.pathname = targetPath
  }
  // 如果没有指定目标路径，保持当前路径不变（已经包含basePath）

  // 移除token参数
  url.searchParams.delete('token')

  // 创建重定向响应
  const response = NextResponse.redirect(url)
  console.log("redirect to url:" + url)

  // 设置token到cookie（7天过期）
  const expires = new Date()
  expires.setDate(expires.getDate() + 7)

  // 动态判断secure属性：HTTPS时为true，HTTP时为false
  const protocol = request.headers.get('x-forwarded-proto') || (request.url.startsWith('https://') ? 'https' : 'http')
  const isSecure = protocol === 'https'

  response.cookies.set('auth_token', token, {
    expires: expires,
    path: '/',
    httpOnly: false, // 允许前端JavaScript访问
    secure: isSecure, // 根据协议动态判断，不依赖NODE_ENV
    sameSite: 'lax'
  })
  console.log("respose cookies auth_token: " + token)
  console.log("cookie secure flag: " + isSecure + " (protocol: " + protocol + ")")

  return response
}

/**
 * Next.js 中间件主函数
 */
export async function middleware(request: NextRequest) {
  const pathname = request.nextUrl.pathname

  // 跳过公共路径
  if (isPublicPath(pathname)) {
    return NextResponse.next()
  }

  // 获取token（支持SearchParam、Cookie、Header）
  const { token, fromSearchParam } = getTokenFromRequest(request)

  // 如果没有token，重定向到info页面
  if (!token) {
    return createInfoRedirect(request, 'no_token')
  }

  // 如果token来自SearchParam，先验证token，然后设置cookie并重定向
  if (fromSearchParam) {
    // 验证token
    const result = await checkTokenAndPermission(token, pathname)
    console.log("check token permission result[SearchParam]:" + JSON.stringify(result, null, 2))

    if (!result.valid) {
      return createInfoRedirect(request, result.reason!, result.userInfo)
    }

    // 根路径在设置 cookie 的同时直接重定向到默认首页，避免丢 cookie 或被 '/' 鉴权拦截
    if (isRootPath(pathname)) {
      return createRedirectWithTokenCookie(request, token, getHomeTargetPath(request))
    }

    // token有效，设置cookie并重定向到当前页面（去掉token参数）
    return createRedirectWithTokenCookie(request, token)
  }

  // 验证token并检查权限
  const result = await checkTokenAndPermission(token, pathname)
  console.log("check token permission result[NotSearchParam]:" + JSON.stringify(result, null, 2))

  if (!result.valid) {
    return createInfoRedirect(request, result.reason!, result.userInfo)
  }

  // 根路径在 token 有效后直接重定向到默认首页，由目标页承担 RBAC 权限校验
  if (isRootPath(pathname)) {
    const url = new URL(request.url)
    url.pathname = getHomeTargetPath(request)
    return NextResponse.redirect(url)
  }

  // 如果是管理员路径但用户不是管理员
  if (isAdminPath(pathname) && !result.hasPageAccess) {
    return createInfoRedirect(request, 'no_permission', result.userInfo)
  }

  // 对于所有路径（包括管理员路径和普通页面），检查页面访问权限
  if (result.hasPageAccess === false) {
    return createInfoRedirect(request, result.reason || 'no_permission', result.userInfo)
  }

  // 权限检查通过，继续处理请求
  const response = NextResponse.next()

  return response
}

/**
 * 中间件配置
 * 定义哪些路径需要经过中间件处理
 */
export const config = {
  matcher: [
    /*
     * 匹配所有路径，除了：
     * - api routes (以 /api/ 开头)
     * - _next/static (静态文件)
     * - _next/image (图片优化)
     * - favicon.ico (网站图标)
     * - public文件夹中的文件
     */
    '/((?!api|_next/static|_next/image|favicon.ico|static|images|fonts).*)',
  ],
}