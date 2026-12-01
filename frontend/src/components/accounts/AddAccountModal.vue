<script setup lang="ts">
import { ref, watch, onUnmounted, computed } from 'vue'
import { Phone, QrCode, FileDown, KeyRound } from 'lucide-vue-next'
import Modal from '../Modal.vue'
import {
  startAccountLogin,
  verifyAccountLogin,
  updateAccount,
  startQrLogin,
  getQrLoginStatus,
  submitQrPassword,
  cancelQrLogin,
  importAccountSession,
  importAccountSessionFile,
  previewTDataAccounts,
  type TDataAccountEntry,
  getPasskeyStatus,
  passkeyLogin,
  submitPasskeyPassword,
} from '../../lib/api'
import { getAuthToken } from '../../lib/api/core'
import { listProxies, availableProxyOptions, sortProxyOptions, type ProxyItem } from '../../lib/api/proxies'
import { loginProxyPayload, poolProxyOptionLabel, type LoginProxyMode } from '../../lib/login-proxy'
import { useI18n } from '../../composables/useI18n'
import { useToast } from '../../composables/useToast'
import { startChainPoll, type ChainPollHandle } from '../../lib/chain-poll'
import { getErrorCode, getLocalizedErrorMessage, getRawErrorMessage } from '../../lib/types'
import { devLog } from '../../lib/devLog'

const { t } = useI18n()
const toast = useToast()

const props = defineProps<{ isOpen: boolean, initialMethod?: 'code' | 'qr' | 'import' | 'passkey', initialAccountName?: string }>()
const emit = defineEmits<{ (e: 'close'): void, (e: 'success'): void }>()

const loginMethod = ref<'code' | 'qr' | 'import' | 'passkey'>('code')

const form = ref({
  account_name: '',
  remark: '',
  phone_number: '',
  phone_code: '',
  password: '',
  proxy: '',
  session_content: '',
  tdata_password: '',
  credential_id: '',
  private_key_pem: '',
  user_handle: '',
})

const loading = ref(false)
const error = ref('')

// Import session specific
const importSubtype = ref<'file' | 'string'>('file')
const selectedFile = ref<File | null>(null)
const selectedFileName = ref('')
const forceOverwrite = ref(false)
const highlightTdataPassword = ref(false)
const tdataPasswordInputRef = ref<HTMLInputElement | null>(null)

// TData 多账号预览：选 zip 后点“预览账号”列出包里的号，挑一个再导
const tdataAccounts = ref<TDataAccountEntry[]>([])
const tdataPreviewLoading = ref(false)
const selectedTdataIndex = ref<number | null>(null)
const isTdataZip = computed(() => !!selectedFile.value && /\.zip$/i.test(selectedFile.value.name))

const resetTdataPreview = () => {
  tdataAccounts.value = []
  selectedTdataIndex.value = null
}

const handlePreviewTdata = async () => {
  if (!selectedFile.value) return
  const token = getAuthToken()
  if (!token) return
  tdataPreviewLoading.value = true
  error.value = ''
  highlightTdataPassword.value = false
  try {
    const res = await previewTDataAccounts(
      token,
      selectedFile.value,
      form.value.tdata_password || undefined,
    )
    tdataAccounts.value = res.accounts || []
    selectedTdataIndex.value = null
    if (tdataAccounts.value.length === 0) {
      error.value = t('addAccount.tdataNoAccounts')
    }
  } catch (e: unknown) {
    const code = getErrorCode(e)
    const msg = getRawErrorMessage(e)
    if (code === 'TDATA_CONVERTER_UNAVAILABLE' || msg.includes('TDATA_CONVERTER_UNAVAILABLE')) {
      error.value = t('addAccount.tdataConverterUnavailable')
    } else if (code === 'TDATA_PASSWORD_REQUIRED' || msg.includes('TDATA_PASSWORD_REQUIRED')) {
      error.value = t('addAccount.tdataPasswordRequired')
      highlightTdataPassword.value = true
      tdataPasswordInputRef.value?.focus()
    } else if (code === 'TDATA_PASSWORD_INVALID' || msg.includes('TDATA_PASSWORD_INVALID')) {
      error.value = t('addAccount.tdataPasswordInvalid')
      highlightTdataPassword.value = true
      tdataPasswordInputRef.value?.focus()
    } else if (code === 'TDATA_NO_ACCOUNTS' || msg.includes('TDATA_NO_ACCOUNTS')) {
      error.value = t('addAccount.tdataNoAccounts')
    } else {
      error.value = getLocalizedErrorMessage(e, t) || t('addAccount.tdataPreviewFailed')
    }
  } finally {
    tdataPreviewLoading.value = false
  }
}

const handleFileChange = (e: Event) => {
  const input = e.target as HTMLInputElement
  if (input.files && input.files[0]) {
    selectedFile.value = input.files[0]
    selectedFileName.value = input.files[0].name
    highlightTdataPassword.value = false
    resetTdataPreview()
    if (!form.value.account_name) {
      const baseName = input.files[0].name.replace(/\.(session|zip)$/i, '').trim()
      if (baseName) {
        form.value.account_name = baseName
      }
    }
  }
}

// 验证码重发倒计时：防止重复点击触发 Telegram 限流
const codeCountdown = ref(0)
let codeTimer: number | undefined

const stopCodeCountdown = () => {
  if (codeTimer !== undefined) {
    window.clearInterval(codeTimer)
    codeTimer = undefined
  }
}

const startCodeCountdown = () => {
  stopCodeCountdown()
  codeCountdown.value = 60
  codeTimer = window.setInterval(() => {
    codeCountdown.value -= 1
    if (codeCountdown.value <= 0) stopCodeCountdown()
  }, 1000)
}

// 登录代理选择：与编辑账号弹窗一致（继承全局 / 直连 / 指定池代理 / 自定义 URL）
const proxyMode = ref<LoginProxyMode>('inherit')
const proxyId = ref('')
const poolProxies = ref<ProxyItem[]>([])
const poolFailed = ref(false)
const poolLoading = ref(false)
/** 下拉选项：先去掉已被其他账号占用的，再按名称自然排序（新账号没有已绑代理） */
const sortedPoolProxies = computed(() =>
  sortProxyOptions(availableProxyOptions(poolProxies.value)),
)

const loadPool = async () => {
  const token = getAuthToken()
  if (!token) return
  poolLoading.value = true
  try {
    poolFailed.value = false
    const res = await listProxies(token)
    poolProxies.value = res.proxies
  } catch {
    // 代理池加载失败：退回自由文本输入，不阻塞登录
    poolFailed.value = true
    poolProxies.value = []
  } finally {
    poolLoading.value = false
  }
}

// Code login specific
const phoneCodeHash = ref('')
const codeSent = ref(false)

// Passkey login specific
const passkeyId = ref('')
const passkeyNeedPassword = ref(false)
const showPrivateKey = ref(false)
const passkeyStatus = ref<{ passkey_available: boolean, api_is_custom: boolean } | null>(null)
// Private key is masked by default (-webkit-text-security); toggling
// reveals the pasted PEM. The textarea keeps newlines so the PEM
// stays parseable, unlike a single-line password input.
const privateKeyStyle = computed(() => showPrivateKey.value ? {} : { '-webkit-text-security': 'disc' })

const checkPasskeyStatus = async () => {
  const token = getAuthToken()
  if (!token) return
  try {
    passkeyStatus.value = await getPasskeyStatus(token)
  } catch (e: unknown) {
    devLog.warn('getPasskeyStatus failed:', getLocalizedErrorMessage(e, t))
  }
}

// QR login specific
const qrImage = ref('')
const loginId = ref('')
/** 二维码加载失败/已过期：清空图片后展示错误占位与重新获取入口 */
const qrLoadFailed = ref(false)
let pollHandle: ChainPollHandle | null = null

const handleQrImageError = () => {
  qrImage.value = ''
  qrLoadFailed.value = true
}

const reset = async () => {
  pollHandle?.stop()
  pollHandle = null
  if (loginId.value) {
    try {
      const token = getAuthToken()
      if (token) await cancelQrLogin(token, loginId.value)
    } catch (e: unknown) {
      devLog.warn('cancelQrLogin failed:', getLocalizedErrorMessage(e, t))
    }
  }
  form.value = {
    account_name: props.initialAccountName || '',
    remark: '',
    phone_number: '',
    phone_code: '',
    password: '',
    proxy: '',
    session_content: '',
    tdata_password: '',
    credential_id: '',
    private_key_pem: '',
    user_handle: '',
  }
  passkeyId.value = ''
  passkeyNeedPassword.value = false
  showPrivateKey.value = false
  passkeyStatus.value = null
  highlightTdataPassword.value = false
  phoneCodeHash.value = ''
  error.value = ''
  codeSent.value = false
  stopCodeCountdown()
  codeCountdown.value = 0
  qrImage.value = ''
  qrLoadFailed.value = false
  loginId.value = ''
  selectedFile.value = null
  selectedFileName.value = ''
  forceOverwrite.value = false
  resetTdataPreview()
  importSubtype.value = 'file'
  loading.value = false
  proxyMode.value = 'inherit'
  proxyId.value = ''
}

watch(() => props.isOpen, (val) => {
  if (val) {
    if (props.initialMethod) loginMethod.value = props.initialMethod
    reset()
    void loadPool()
    if (loginMethod.value === 'passkey') void checkPasskeyStatus()
  } else {
    reset()
  }
})

// 仅在弹窗打开时切换登录方式才重置，避免 open 时赋值 method 与 reset 竞态
watch(loginMethod, () => {
  if (!props.isOpen) return
  const accountName = form.value.account_name
  const remark = form.value.remark
  const password = form.value.password
  const proxy = form.value.proxy
  const proxyModeSaved = proxyMode.value
  const proxyIdSaved = proxyId.value
  const tdataPassword = form.value.tdata_password
  reset()
  form.value.account_name = accountName
  form.value.remark = remark
  form.value.password = password
  form.value.proxy = proxy
  proxyMode.value = proxyModeSaved
  proxyId.value = proxyIdSaved
  form.value.tdata_password = tdataPassword
  if (loginMethod.value === 'passkey') void checkPasskeyStatus()
})

const handleClose = () => {
  reset()
  emit('close')
}

/** 登录成功后保存备注：失败仅告警，不阻断登录流程 */
const saveRemarkIfPresent = async (token: string) => {
  if (!form.value.remark) return
  try {
    await updateAccount(token, form.value.account_name, { remark: form.value.remark })
  } catch (err) {
    devLog.warn('登录成功但备注保存失败', err)
  }
}

/** 账号名自动填充：用户没填账号名时，用登录成功返回的账号自身显示名
 *（Telegram 名字 → username → 后端派生的账号名）填充，不留空。 */
const fillAccountNameFromInfo = (info: {
  first_name?: string | null
  username?: string | null
  account_name?: string | null
  account?: { first_name?: string | null, username?: string | null, name?: string | null } | null
}) => {
  if (form.value.account_name) return
  const account = info.account
  const name = info.first_name?.trim()
    || info.username?.trim()
    || account?.first_name?.trim()
    || account?.username?.trim()
    || account?.name?.trim()
    || info.account_name?.trim()
  if (name) form.value.account_name = name
}

// ============ QR Login Logic ============

const pollStatus = async (token: string, lid: string) => {
  try {
    const res = await getQrLoginStatus(token, lid)
    if (res.status === 'success') {
      pollHandle?.stop()
      pollHandle = null
      fillAccountNameFromInfo(res)
      await saveRemarkIfPresent(token)
      loading.value = false
      toast.success(t('addAccount.loginSuccess'))
      emit('success')
      handleClose()
    } else if (res.status === 'waiting_for_password' || res.status === 'password_required') {
      // 如果已经填了密码，自动提交
      if (form.value.password) {
        pollHandle?.stop()
        pollHandle = null
        handleQrPasswordSubmit(token, lid)
      } else {
        error.value = t('addAccount.needPassword')
        pollHandle?.stop()
        pollHandle = null
        loading.value = false
      }
    } else if (res.status === 'failed' || res.status === 'expired') {
      pollHandle?.stop()
      pollHandle = null
      // 二维码已失效：清空图片避免用户继续扫描无意义的旧码
      qrImage.value = ''
      error.value = res.status === 'expired' ? t('addAccount.qrExpired') : (res.message || t('addAccount.qrFailed'))
      loading.value = false
    }
  } catch (e) {
    devLog.error('QR Poll error', e)
  }
}

const handleQrPasswordSubmit = async (token: string, lid: string) => {
  loading.value = true
  error.value = ''
  try {
    const res = await submitQrPassword(token, {
      login_id: lid,
      password: form.value.password
    })
    // 如果后端直接返回 success，说明登录已完成，无需再轮询
    if (res.success) {
      fillAccountNameFromInfo(res)
      await saveRemarkIfPresent(token)
      loading.value = false
      toast.success(t('addAccount.loginSuccess'))
      emit('success')
      handleClose()
      return
    }
    // 否则继续轮询等待最终状态
    pollHandle?.stop()
    pollHandle = startChainPoll(() => pollStatus(token, lid), { intervalMs: 3000 })
  } catch (e: unknown) {
    error.value = getLocalizedErrorMessage(e, t, t('addAccount.passwordFailed'))
    loading.value = false
  }
}

const handleGetQr = async () => {
  if (!form.value.account_name) {
    error.value = t('addAccount.nameRequired')
    return
  }
  const token = getAuthToken()
  if (!token) return

  loading.value = true
  error.value = ''
  try {
    const res = await startQrLogin(token, {
      account_name: form.value.account_name,
      ...loginProxyPayload(proxyMode.value, proxyId.value, form.value.proxy),
    })
    loginId.value = res.login_id
    qrImage.value = res.qr_image || ''
    qrLoadFailed.value = false
    
    pollHandle?.stop()
    pollHandle = startChainPoll(() => pollStatus(token, res.login_id), { intervalMs: 3000 })
  } catch (e: unknown) {
    error.value = getLocalizedErrorMessage(e, t, t('addAccount.getQrFailed'))
  } finally {
    loading.value = false
  }
}

// ============ Code Login Logic ============

const handleSendCode = async () => {
  if (!form.value.phone_number) {
    error.value = t('addAccount.namePhoneRequired')
    return
  }
  // 账号名没填就用手机号当账号名，不用用户再想一个名字
  if (!form.value.account_name) {
    form.value.account_name = form.value.phone_number.replace(/[^0-9]/g, '')
  }
  if (!form.value.account_name) {
    error.value = t('addAccount.namePhoneRequired')
    return
  }
  const token = getAuthToken()
  if (!token) return

  loading.value = true
  error.value = ''
  try {
    const res = await startAccountLogin(token, {
      account_name: form.value.account_name,
      phone_number: form.value.phone_number,
      ...loginProxyPayload(proxyMode.value, proxyId.value, form.value.proxy),
    })
    phoneCodeHash.value = res.phone_code_hash
    codeSent.value = true
    toast.info(t('addAccount.codeSent'))
    startCodeCountdown()
  } catch (e: unknown) {
    error.value = getLocalizedErrorMessage(e, t, t('addAccount.sendCodeFailed'))
  } finally {
    loading.value = false
  }
}

/**
 * 保存动作统一收尾：校验早退、成功关窗、抛错三条路径都经 finally 复位 loading，
 * 避免新增分支漏写导致提交按钮永久禁用。
 * 注意：会自行接管 loading 的子流程（如二维码 2FA 提交后继续轮询）不要包进来。
 */
const runSaveStep = async (step: () => Promise<void>) => {
  try {
    await step()
  } finally {
    loading.value = false
  }
}

const handleSave = async () => {
  const token = getAuthToken()
  if (!token) return

  loading.value = true
  error.value = ''

  if (loginMethod.value === 'import') {
    if (!form.value.account_name) {
      error.value = t('addAccount.nameRequired')
      loading.value = false
      return
    }
    highlightTdataPassword.value = false
    await runSaveStep(async () => {
      if (importSubtype.value === 'file') {
        if (!selectedFile.value) {
          error.value = t('addAccount.fileRequired')
          return
        }
        const loginProxy = loginProxyPayload(proxyMode.value, proxyId.value, form.value.proxy)
        await importAccountSessionFile(
          token,
          form.value.account_name,
          selectedFile.value,
          forceOverwrite.value,
          loginProxy.proxy,
          form.value.tdata_password || undefined,
          loginProxy.proxy_id,
          loginProxy.proxy_mode,
          selectedTdataIndex.value ?? undefined,
        )
      } else {
        if (!form.value.session_content.trim()) {
          error.value = t('addAccount.stringRequired')
          return
        }
        await importAccountSession(token, {
          account_name: form.value.account_name,
          session_type: 'string',
          session_content: form.value.session_content.trim(),
          force: forceOverwrite.value,
          ...loginProxyPayload(proxyMode.value, proxyId.value, form.value.proxy),
          tdata_password: form.value.tdata_password || undefined,
        })
      }
      await saveRemarkIfPresent(token)
      toast.success(t('addAccount.importSuccess'))
      emit('success')
      handleClose()
    }).catch((e: unknown) => {
      const code = getErrorCode(e)
      // 保留原始 message：下面按 TDATA_* 错误码子串匹配，不能用已本地化的文案
      const msg = getRawErrorMessage(e)
      if (code === 'TDATA_CONVERTER_UNAVAILABLE' || msg.includes('TDATA_CONVERTER_UNAVAILABLE')) {
        error.value = t('addAccount.tdataConverterUnavailable')
      } else if (code === 'TDATA_PASSWORD_REQUIRED' || msg.includes('TDATA_PASSWORD_REQUIRED')) {
        error.value = t('addAccount.tdataPasswordRequired')
        highlightTdataPassword.value = true
        tdataPasswordInputRef.value?.focus()
      } else if (code === 'TDATA_PASSWORD_INVALID' || msg.includes('TDATA_PASSWORD_INVALID')) {
        error.value = t('addAccount.tdataPasswordInvalid')
        highlightTdataPassword.value = true
        tdataPasswordInputRef.value?.focus()
      } else {
        error.value = getLocalizedErrorMessage(e, t) || t('addAccount.importFailed')
      }
    })
    return
  }

  if (loginMethod.value === 'passkey') {
    if (passkeyNeedPassword.value) {
      if (!form.value.password) {
        error.value = t('addAccount.needPassword')
        loading.value = false
        return
      }
      await runSaveStep(async () => {
        const res = await submitPasskeyPassword(token, {
          passkey_id: passkeyId.value,
          password: form.value.password,
        })
        fillAccountNameFromInfo(res)
        toast.success(t('addAccount.loginSuccess'))
        emit('success')
        handleClose()
      }).catch((e: unknown) => {
        error.value = getLocalizedErrorMessage(e, t) || t('addAccount.passkeyFailed')
      })
      return
    }
    if (!form.value.credential_id.trim() || !form.value.private_key_pem.trim() || !form.value.user_handle.trim()) {
      error.value = t('addAccount.passkeyFieldsRequired')
      loading.value = false
      return
    }
    await runSaveStep(async () => {
      const res = await passkeyLogin(token, {
        credential_id: form.value.credential_id.trim(),
        private_key_pem: form.value.private_key_pem.trim(),
        user_handle: form.value.user_handle.trim(),
        account_name: form.value.account_name || undefined,
        remark: form.value.remark || undefined,
        ...loginProxyPayload(proxyMode.value, proxyId.value, form.value.proxy),
      })
      if (res.need_password && res.passkey_id) {
        passkeyId.value = res.passkey_id
        if (form.value.password) {
          // 二级密码已提前填好：同一提交里直接带上，不用再点一次
          const pwRes = await submitPasskeyPassword(token, {
            passkey_id: res.passkey_id,
            password: form.value.password,
          })
          fillAccountNameFromInfo(pwRes)
          toast.success(t('addAccount.loginSuccess'))
          emit('success')
          handleClose()
          return
        }
        passkeyNeedPassword.value = true
        error.value = t('addAccount.needPassword')
        return
      }
      fillAccountNameFromInfo(res)
      toast.success(t('addAccount.loginSuccess'))
      emit('success')
      handleClose()
    }).catch((e: unknown) => {
      error.value = getLocalizedErrorMessage(e, t) || t('addAccount.passkeyFailed')
    })
    return
  }

  if (loginMethod.value === 'code') {
    if (!phoneCodeHash.value) {
      error.value = t('addAccount.getCodeFirst')
      loading.value = false
      return
    }
    if (!form.value.phone_code) {
      error.value = t('addAccount.enterCode')
      loading.value = false
      return
    }
    await runSaveStep(async () => {
      const res = await verifyAccountLogin(token, {
        account_name: form.value.account_name,
        phone_number: form.value.phone_number,
        phone_code: form.value.phone_code,
        phone_code_hash: phoneCodeHash.value,
        password: form.value.password || undefined,
        ...loginProxyPayload(proxyMode.value, proxyId.value, form.value.proxy),
      })
      fillAccountNameFromInfo(res)
      await saveRemarkIfPresent(token)
      toast.success(t('addAccount.loginSuccess'))
      emit('success')
      handleClose()
    }).catch((e: unknown) => {
      const code = getErrorCode(e)
      if (code === 'SESSION_PASSWORD_NEEDED') {
        error.value = t('addAccount.needPassword')
      } else if (code === 'PASSWORD_HASH_INVALID') {
        error.value = t('addAccount.passwordFailed')
      } else {
        error.value = getLocalizedErrorMessage(e, t) || t('addAccount.verifyFailed')
      }
    })
    return
  }

  // QR Login Save (submit password if waiting)
  if (!loginId.value) {
    error.value = t('addAccount.scanFirst')
    loading.value = false
    return
  }
  if (form.value.password) {
    // handleQrPasswordSubmit 自行管理 loading：提交失败需复位，重启轮询则保持禁用
    await handleQrPasswordSubmit(token, loginId.value)
  } else if (pollHandle?.active) {
    // 没有密码但轮询仍在运行：保留轮询等待扫码完成，
    // 停掉后扫码完成不会再被 pollStatus 检测到
    loading.value = false
    error.value = t('addAccount.waitScan')
  } else {
    pollHandle = null
    error.value = t('addAccount.enterPasswordOrWait')
    loading.value = false
  }
}

onUnmounted(() => {
  pollHandle?.stop(); pollHandle = null
  stopCodeCountdown()
})
</script>

<template>
  <Modal
    :isOpen="isOpen"
    @close="handleClose"
    :title="loginMethod === 'code' ? t('addAccount.codeTitle') : loginMethod === 'qr' ? t('addAccount.qrTitle') : loginMethod === 'passkey' ? t('addAccount.passkeyTitle') : t('addAccount.importTitle')"
  >
    <div class="space-y-4 pb-2">
      <!-- 登录方式分段切换：普通开关按钮组（aria-pressed），
           不用 tablist/tab 角色——tabs 语义承诺方向键漫游与 tabpanel 关联，本组件未实现 -->
      <div class="ui-segment" role="group" :aria-label="t('addAccount.loginMethod')">
        <button
          type="button"
          class="ui-segment-btn"
          :class="loginMethod === 'code' ? 'ui-segment-btn-active' : ''"
          :aria-pressed="loginMethod === 'code'"
          @click="loginMethod = 'code'"
        >
          <Phone class="w-3.5 h-3.5" />
          {{ t('accounts.codeLogin') }}
        </button>
        <button
          type="button"
          class="ui-segment-btn"
          :class="loginMethod === 'qr' ? 'ui-segment-btn-active' : ''"
          :aria-pressed="loginMethod === 'qr'"
          @click="loginMethod = 'qr'"
        >
          <QrCode class="w-3.5 h-3.5" />
          {{ t('accounts.qrLogin') }}
        </button>
        <button
          type="button"
          class="ui-segment-btn"
          :class="loginMethod === 'import' ? 'ui-segment-btn-active' : ''"
          :aria-pressed="loginMethod === 'import'"
          @click="loginMethod = 'import'"
        >
          <FileDown class="w-3.5 h-3.5" />
          {{ t('accounts.importSession') }}
        </button>
        <button
          type="button"
          class="ui-segment-btn"
          :class="loginMethod === 'passkey' ? 'ui-segment-btn-active' : ''"
          :aria-pressed="loginMethod === 'passkey'"
          @click="loginMethod = 'passkey'"
        >
          <KeyRound class="w-3.5 h-3.5" />
          {{ t('accounts.passkeyLogin') }}
        </button>
      </div>

      <div v-if="error" class="ui-alert-error" role="alert">
        {{ error }}
      </div>

      <!-- Common Fields -->
      <div class="space-y-1.5">
        <label class="ui-label" for="add-account-name">{{ t('addAccount.accountName') }}</label>
        <input 
          id="add-account-name"
          v-model="form.account_name"
          type="text" 
          autocomplete="off"
          :placeholder="t('addAccount.accountNamePlaceholder')"
          class="ui-input"
        >
      </div>
      
      <div class="space-y-1.5">
        <label class="ui-label" for="add-account-remark">{{ t('addAccount.remark') }}</label>
        <input 
          id="add-account-remark"
          v-model="form.remark"
          type="text" 
          :placeholder="t('addAccount.remarkPlaceholder')"
          class="ui-input"
        >
      </div>

      <!-- Code specific fields -->
      <template v-if="loginMethod === 'code'">
        <div class="space-y-1.5">
          <label class="ui-label" for="add-account-phone">{{ t('addAccount.phone') }} <span class="text-rose-500">*</span></label>
          <input 
            id="add-account-phone"
            v-model="form.phone_number"
            type="tel" 
            autocomplete="tel"
            :placeholder="t('addAccount.phonePlaceholder')"
            class="ui-input"
          >
        </div>
        <div class="space-y-1.5">
          <label class="ui-label" for="add-account-code">{{ t('addAccount.verifyCode') }} <span class="text-rose-500">*</span></label>
          <div class="flex gap-2">
            <input 
              id="add-account-code"
              v-model="form.phone_code"
              type="text" 
              inputmode="numeric"
              autocomplete="one-time-code"
              :placeholder="t('addAccount.codePlaceholder')"
              class="ui-input flex-1"
            >
            <button 
              @click="handleSendCode"
              :disabled="loading || !form.account_name || !form.phone_number || codeCountdown > 0"
              class="ui-btn-secondary !px-4 !py-2 whitespace-nowrap"
            >
              {{ codeCountdown > 0 ? t('addAccount.resendIn', { s: codeCountdown }) : codeSent ? t('addAccount.resendCode') : t('addAccount.getCode') }}
            </button>
          </div>
        </div>
      </template>

      <!-- Import specific fields -->
      <template v-if="loginMethod === 'import'">
        <div class="space-y-3">
          <!-- Import Subtype Radio -->
          <div class="flex gap-4 items-center">
            <span class="text-xs font-medium text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)]">{{ t('addAccount.importType') }}:</span>
            <label class="flex items-center gap-1.5 text-xs text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)] cursor-pointer">
              <input type="radio" value="file" v-model="importSubtype" class="text-sky-600 focus:ring-sky-500" />
              {{ t('addAccount.importFile') }}
            </label>
            <label class="flex items-center gap-1.5 text-xs text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)] cursor-pointer">
              <input type="radio" value="string" v-model="importSubtype" class="text-sky-600 focus:ring-sky-500" />
              {{ t('addAccount.importString') }}
            </label>
          </div>

          <!-- File Upload -->
          <div v-if="importSubtype === 'file'" class="space-y-1.5">
            <label class="ui-label" for="add-account-file-btn">{{ t('addAccount.sessionFile') }} <span class="text-rose-500">*</span></label>
            <div class="flex items-center gap-3">
              <label id="add-account-file-btn" class="ui-btn-secondary !px-4 !py-2 cursor-pointer whitespace-nowrap">
                {{ t('addAccount.selectFile') }}
                <input
                  type="file"
                  accept=".session,.zip"
                  class="hidden"
                  @change="handleFileChange"
                />
              </label>
              <span class="text-xs text-[var(--sp-text-muted)] truncate max-w-xs">{{ selectedFileName || t('addAccount.sessionFileHint') }}</span>
            </div>
          </div>

          <!-- TData Password (shown when importSubtype === 'file') -->
          <div v-if="importSubtype === 'file'" class="space-y-1.5">
            <label class="ui-label" for="add-account-tdata-password">
              {{ t('addAccount.tdataPassword') }}
            </label>
            <input
              id="add-account-tdata-password"
              ref="tdataPasswordInputRef"
              v-model="form.tdata_password"
              type="password"
              :placeholder="t('addAccount.tdataPasswordPlaceholder')"
              class="ui-input transition-colors duration-150"
              :class="{ '!border-rose-500 !ring-1 !ring-rose-500': highlightTdataPassword }"
            />
          </div>

          <!-- TData Accounts Preview (zip only, e.g. AyuGram multi-account tdata) -->
          <div v-if="importSubtype === 'file' && isTdataZip" class="space-y-1.5">
            <button
              type="button"
              class="ui-btn-secondary !px-4 !py-2"
              :disabled="tdataPreviewLoading"
              @click="handlePreviewTdata"
            >
              {{ tdataPreviewLoading ? t('addAccount.tdataPreviewing') : t('addAccount.tdataPreview') }}
            </button>
            <div v-if="tdataAccounts.length > 0" class="space-y-1.5 pt-1">
              <p class="text-xs text-[var(--sp-text-muted)]">{{ t('addAccount.tdataPickAccount') }}</p>
              <label
                v-for="acc in tdataAccounts"
                :key="acc.index"
                class="flex items-center gap-2 text-sm cursor-pointer"
              >
                <input
                  type="radio"
                  :value="acc.index"
                  v-model="selectedTdataIndex"
                  class="text-sky-600 focus:ring-sky-500"
                />
                <span class="font-mono">{{ acc.user_id }}</span>
                <span v-if="!acc.is_authorized" class="text-xs text-amber-500">{{ t('addAccount.tdataNotAuthorized') }}</span>
              </label>
              <p class="text-[11px] text-[var(--sp-text-muted)]">{{ t('addAccount.tdataPickHint') }}</p>
            </div>
          </div>

          <!-- StringSession Input -->
          <div v-else class="space-y-1.5">
            <label class="ui-label" for="add-account-session-string">{{ t('addAccount.sessionString') }} <span class="text-rose-500">*</span></label>
            <textarea
              id="add-account-session-string"
              v-model="form.session_content"
              rows="3"
              :placeholder="t('addAccount.sessionStringPlaceholder')"
              class="ui-input font-mono text-xs"
            ></textarea>
          </div>

          <!-- Force Overwrite Option -->
          <div class="flex items-center gap-2 pt-1">
            <input
              id="add-account-force"
              type="checkbox"
              v-model="forceOverwrite"
              class="h-4 w-4 rounded border-[var(--sp-border-strong)] text-sky-600 focus:ring-sky-500"
            />
            <label for="add-account-force" class="text-xs text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)] cursor-pointer">
              {{ t('addAccount.forceOverwrite') }}
              <span class="text-[var(--sp-text-muted)] text-[11px] ml-1">({{ t('addAccount.forceOverwriteHint') }})</span>
            </label>
          </div>
        </div>
      </template>

      <!-- Passkey specific fields -->
      <template v-if="loginMethod === 'passkey'">
        <p class="text-xs text-[var(--sp-text-muted)]">{{ t('addAccount.passkeyHint') }}</p>
        <div v-if="passkeyStatus && !passkeyStatus.passkey_available" class="ui-alert-error" role="alert">
          {{ t('addAccount.passkeyUnavailable') }}
        </div>
        <div v-if="passkeyStatus && passkeyStatus.passkey_available && !passkeyStatus.api_is_custom" class="text-xs text-amber-600 dark:text-amber-400">
          {{ t('addAccount.passkeySharedApiWarning') }}
        </div>
        <div class="space-y-1.5">
          <label class="ui-label" for="add-account-credential-id">{{ t('addAccount.passkeyCredentialId') }} <span class="text-rose-500">*</span></label>
          <input
            id="add-account-credential-id"
            v-model="form.credential_id"
            type="text"
            autocomplete="off"
            spellcheck="false"
            :placeholder="t('addAccount.passkeyCredentialIdPlaceholder')"
            class="ui-input font-mono text-xs"
          >
        </div>
        <div class="space-y-1.5">
          <div class="flex items-center justify-between">
            <label class="ui-label" for="add-account-private-key">{{ t('addAccount.passkeyPrivateKey') }} <span class="text-rose-500">*</span></label>
            <button
              type="button"
              class="text-xs text-sky-600 dark:text-sky-400 hover:underline"
              @click="showPrivateKey = !showPrivateKey"
            >
              {{ showPrivateKey ? t('addAccount.passkeyHideKey') : t('addAccount.passkeyShowKey') }}
            </button>
          </div>
          <textarea
            id="add-account-private-key"
            v-model="form.private_key_pem"
            rows="4"
            autocomplete="off"
            spellcheck="false"
            :placeholder="t('addAccount.passkeyPrivateKeyPlaceholder')"
            class="ui-input font-mono text-xs"
            :style="privateKeyStyle"
          ></textarea>
        </div>
        <div class="space-y-1.5">
          <label class="ui-label" for="add-account-user-handle">{{ t('addAccount.passkeyUserHandle') }} <span class="text-rose-500">*</span></label>
          <input
            id="add-account-user-handle"
            v-model="form.user_handle"
            type="text"
            autocomplete="off"
            spellcheck="false"
            :placeholder="t('addAccount.passkeyUserHandlePlaceholder')"
            class="ui-input font-mono text-xs"
          >
        </div>
        <!-- 2FA password: always shown in passkey mode (may be left empty on first submit) -->
        <div class="space-y-1.5">
          <label class="ui-label" for="add-account-passkey-2fa">{{ t('addAccount.cloudPassword') }}</label>
          <input
            id="add-account-passkey-2fa"
            v-model="form.password"
            type="password"
            autocomplete="off"
            :placeholder="t('addAccount.cloudPasswordPlaceholder')"
            class="ui-input"
          >
        </div>
      </template>

      <!-- Cloud Password (only for Code & QR) -->
      <div v-if="loginMethod === 'code' || loginMethod === 'qr'" class="space-y-1.5">
        <label class="ui-label" for="add-account-2fa">{{ t('addAccount.cloudPassword') }}</label>
        <input 
          id="add-account-2fa"
          v-model="form.password"
          type="password" 
          autocomplete="new-password"
          :placeholder="t('addAccount.cloudPasswordPlaceholder')"
          class="ui-input"
        >
      </div>

      <!-- Proxy for ALL：与编辑账号一致（继承全局 / 直连 / 指定池代理 / 自定义 URL） -->
      <div class="space-y-1.5">
        <span class="ui-label">{{ t('addAccount.proxy') }}</span>
        <div class="flex flex-wrap gap-x-4 gap-y-1.5">
          <label class="flex items-center gap-1.5 text-xs text-[var(--sp-text-secondary)] cursor-pointer">
            <input v-model="proxyMode" type="radio" value="inherit" class="!w-auto">
            {{ t('addAccount.proxyModeInherit') }}
          </label>
          <label class="flex items-center gap-1.5 text-xs text-[var(--sp-text-secondary)] cursor-pointer">
            <input v-model="proxyMode" type="radio" value="direct" class="!w-auto">
            {{ t('addAccount.proxyModeDirect') }}
          </label>
          <label class="flex items-center gap-1.5 text-xs text-[var(--sp-text-secondary)] cursor-pointer">
            <input v-model="proxyMode" type="radio" value="pool" class="!w-auto" :disabled="!poolLoading && poolProxies.length === 0">
            {{ t('addAccount.proxyModePool') }}
          </label>
          <label class="flex items-center gap-1.5 text-xs text-[var(--sp-text-secondary)] cursor-pointer">
            <input v-model="proxyMode" type="radio" value="custom" class="!w-auto">
            {{ t('addAccount.proxyModeCustom') }}
          </label>
        </div>
        <p v-if="poolFailed" class="text-xs text-[var(--sp-text-muted)]">{{ t('addAccount.proxyLoadFailed') }}</p>
        <select
          v-if="proxyMode === 'pool'"
          v-model="proxyId"
          class="ui-input"
          :aria-label="t('addAccount.proxyModePool')"
        >
          <option value="" disabled>{{ t('addAccount.proxySelectPlaceholder') }}</option>
          <option v-for="p in sortedPoolProxies" :key="p.id" :value="p.id">
            {{ poolProxyOptionLabel(p) }}
          </option>
        </select>
        <input
          v-if="proxyMode === 'custom'"
          id="add-account-proxy"
          v-model="form.proxy"
          type="text"
          :placeholder="t('addAccount.proxyPlaceholder')"
          class="ui-input"
        >
      </div>

      <!-- QR specific block -->
      <div v-if="loginMethod === 'qr'" class="ui-form-section mt-2">
        <div class="flex justify-between items-center mb-4">
          <span class="text-sm text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)] font-medium">{{ t('addAccount.qrHint') }}</span>
          <button 
            @click="handleGetQr"
            :disabled="loading"
            class="px-3 py-1.5 text-xs bg-[var(--sp-surface)] dark:bg-[var(--sp-surface-muted)] hover:bg-[var(--sp-surface-muted)] dark:bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)] dark:text-[var(--sp-text)] rounded-sm border border-[var(--sp-border-strong)] dark:border-[var(--sp-border)] transition-colors disabled:opacity-50"
          >
            {{ t('addAccount.getQr') }}
          </button>
        </div>
        <div class="flex justify-center items-center h-48 w-full bg-[var(--sp-surface)] dark:bg-[var(--sp-surface-elevated)] rounded-[var(--sp-radius)] border border-[var(--sp-border)] dark:border-[var(--sp-border)]">
          <img v-if="qrImage" :src="qrImage" class="w-40 h-40" alt="" @error="handleQrImageError" />
          <div v-else class="flex flex-col items-center gap-2">
            <span class="text-sm text-[var(--sp-text-muted)]">{{ qrLoadFailed ? t('addAccount.qrLoadFailed') : t('addAccount.qrArea') }}</span>
            <button
              v-if="qrLoadFailed"
              type="button"
              class="text-xs text-sky-600 dark:text-sky-400 hover:underline"
              :disabled="loading"
              @click="handleGetQr"
            >
              {{ t('addAccount.retry') }}
            </button>
          </div>
        </div>
      </div>
    </div>

    <template #footer>
      <div class="w-full flex justify-end gap-3">
        <button 
          @click="handleClose"
          class="ui-btn-secondary !border-transparent !bg-transparent !px-5 !py-2"
        >
          {{ t('common.cancel') }}
        </button>
        <button 
          @click="handleSave"
          :disabled="loading"
          class="ui-btn-primary !px-5 !py-2"
        >
          {{ loading ? t('common.processing') : t('addAccount.confirmSave') }}
        </button>
      </div>
    </template>
  </Modal>
</template>
